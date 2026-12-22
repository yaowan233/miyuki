"""
Bot Load Balancer Interceptor

This module patches adapter bot event handlers so a balanced bot is selected
before the event reaches matchers.
"""

import asyncio
import functools
import time
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from typing import Any

from nonebot import get_bots, get_driver, get_plugin_config, logger
from nonebot.adapters import Bot, Event
from nonebot.exception import ActionFailed, AdapterException

from .balancer import get_balancer
from .config import Config, ScopedConfig

_config: ScopedConfig | None = None


def _get_config() -> ScopedConfig:
    global _config
    if _config is None:
        _config = get_plugin_config(Config).bot_load_balancer
    return _config


@dataclass(frozen=True)
class _Delivery:
    origin: str
    session: str | None
    # Only accounts that received this command can safely quote it.
    message_ids: dict[str, int | str | None]


class BotEventInterceptor:
    """Event dispatch interceptor for session-level load balancing."""

    def __init__(self):
        self._original_handle_event_methods: dict[type[Bot], Any] = {}
        self._original_call_api_methods: dict[type[Bot], Any] = {}
        self._patched = False
        self._event_pair_lock = asyncio.Lock()
        self._pending_events: dict[str, dict[str, Any]] = {}
        self._resolved_events: dict[str, float] = {}
        self._event_pair_wait = 0.05
        self._resolved_event_ttl = 0.5
        self._delivery: ContextVar[_Delivery | None] = ContextVar("bot_delivery", default=None)
        
        # Get COMMAND_START from NoneBot config
        try:
            driver_config = get_driver().config
            self._command_start = getattr(driver_config, "command_start", {"/"})
            logger.debug(f"[Bot Load Balancer] Using COMMAND_START: {self._command_start}")
        except Exception as e:
            logger.warning(f"[Bot Load Balancer] Failed to get COMMAND_START, using default: {e}")
            self._command_start = {"/"}

    def _is_at_bot(self, event: Event, bot_id: str) -> bool:
        """Check if this event is @mentioning a specific bot."""
        try:
            # Check if event has to_me attribute (NoneBot's built-in @bot detection)
            if hasattr(event, "to_me") and event.to_me:
                # Check if message contains specific bot ID
                raw_message = getattr(event, "raw_message", None) or str(
                    getattr(event, "message", "")
                )
                # OneBot V11 CQ code format: [CQ:at,qq=bot_id]
                if f"[CQ:at,qq={bot_id}]" in raw_message:
                    return True
        except Exception:
            pass
        return False
    
    def _should_balance(self, event: Event) -> bool:
        """Check if this event should use load balancing."""
        if self._is_bot_message(event):
            return False
        
        # Check if message starts with a skip command
        try:
            raw_message = getattr(event, "raw_message", None) or str(
                getattr(event, "message", "")
            )
            for skip_cmd in _get_config().skip_balance_commands:
                if raw_message.strip().startswith(f"/{skip_cmd}") or raw_message.strip().startswith(skip_cmd):
                    logger.debug(
                        f"[Bot Load Balancer] Skipping load balance for command: {skip_cmd}"
                    )
                    return False
        except Exception:
            pass
        
        return hasattr(event, "group_id") or (
            hasattr(event, "scene") and hasattr(event.scene, "id")
        )

    def _is_bot_message(self, event: Event) -> bool:
        """Ignore messages sent by connected bots themselves."""
        try:
            return event.get_user_id() in get_bots()
        except Exception:
            return False

    def _get_session_id(self, event: Event) -> str | None:
        """Extract a stable session identifier from the event."""
        if hasattr(event, "group_id"):
            return str(event.group_id)
        if hasattr(event, "scene") and hasattr(event.scene, "id"):
            return str(event.scene.id)
        return None

    def _get_event_key(self, event: Event) -> str | None:
        """Build a stable key so the same incoming event is handled once."""
        session_id = self._get_session_id(event)
        if not session_id:
            return None

        user_id = None
        try:
            user_id = event.get_user_id()
        except Exception:
            pass

        raw_message = getattr(event, "raw_message", None) or str(
            getattr(event, "message", "")
        )
        return f"{event.get_type()}:{session_id}:{user_id}:{raw_message}"

    async def _resolve_paired_event(self, event_key: str):
        """Choose one arrived bot/event pair for this logical event."""
        await asyncio.sleep(self._event_pair_wait)

        async with self._event_pair_lock:
            pending = self._pending_events.pop(event_key, None)
            if pending is None:
                return

            config = _get_config()
            primary = config.primary_bot_id_list if config.balance_mode == "send" else []
            arrivals: dict[str, tuple[Bot, Event, float]] = pending["arrivals"]
            handlers = {
                key: bot for key, (bot, _, _) in arrivals.items()
                if not primary or key in primary
            }
            # A secondary arriving alone must not suppress a late primary.
            if handlers:
                self._resolved_events[event_key] = time.monotonic() + self._resolved_event_ttl

        session_id = pending["session_id"]
        waiters = pending["waiters"]

        selected_bot_id: str | None = None
        if handlers:
            arrival_times = {bot_id: arrived_at for bot_id, (_, _, arrived_at) in arrivals.items()}
            first_arrival_bot_id = min(arrival_times, key=arrival_times.get)
            first_arrival_at = arrival_times[first_arrival_bot_id]
            lag_ms = int((max(arrival_times.values()) - first_arrival_at) * 1000)

            if len(handlers) == 1 or not session_id:
                selected_bot_id = next(iter(handlers))
            else:
                try:
                    balancer = get_balancer()
                    # In send mode, use sticky session for event handling to maintain game state
                    selected_bot = await balancer.select_bot(
                        session_id,
                        candidate_bots=handlers,
                        sticky=True,  # Always use sticky for event handling in send mode
                    )
                    if selected_bot is not None:
                        selected_bot_id = selected_bot.self_id
                except Exception as e:
                    logger.warning(
                        f"[Bot Load Balancer] Failed to select paired bot, using first arrival: {e}"
                    )

            if selected_bot_id is None:
                selected_bot_id = next(iter(handlers))

            logger.info(
                f"[Bot Load Balancer] Paired event for session {session_id} with {len(arrivals)} "
                f"arrival(s), lag={lag_ms}ms, selected={selected_bot_id} (sticky=true)"
            )

            if selected_bot_id != first_arrival_bot_id:
                logger.info(
                    f"[Bot Load Balancer] Switched bot: {first_arrival_bot_id} -> "
                    f"{selected_bot_id} for session {session_id}"
                )

        message_ids = {
            bot_id: getattr(event, "message_id", None)
            for bot_id, (_, event, _) in arrivals.items()
        }
        for bot_id, waiter in waiters.items():
            if waiter.done():
                continue
            waiter.set_result(message_ids if bot_id == selected_bot_id else None)

    async def _pair_event(self, bot: Bot, event: Event) -> dict[str, int | str | None] | None:
        """Wait briefly for duplicate deliveries, then pick one bot-owned event."""
        event_key = self._get_event_key(event)
        if not event_key:
            return {bot.self_id: getattr(event, "message_id", None)}

        async with self._event_pair_lock:
            now = time.monotonic()
            expired_keys = [
                key
                for key, expires_at in self._resolved_events.items()
                if expires_at <= now
            ]
            for key in expired_keys:
                self._resolved_events.pop(key, None)

            if event_key in self._resolved_events:
                return None

            pending = self._pending_events.get(event_key)
            if pending is None:
                pending = {
                    "session_id": self._get_session_id(event),
                    "arrivals": {},
                    "waiters": {},
                    "resolver": None,
                }
                self._pending_events[event_key] = pending

            if bot.self_id in pending["waiters"]:
                return None

            loop = asyncio.get_running_loop()
            waiter = loop.create_future()
            pending["arrivals"][bot.self_id] = (bot, event, time.monotonic())
            pending["waiters"][bot.self_id] = waiter

            resolver = pending["resolver"]
            if resolver is None or resolver.done():
                pending["resolver"] = asyncio.create_task(
                    self._resolve_paired_event(event_key)
                )

        return await waiter

    async def _record_assignment(self, bot_id: str, session_id: str) -> bool:
        """Record that a bot starts handling an event."""
        try:
            balancer = get_balancer()
            await balancer.record_assignment(bot_id, session_id)
            return True
        except Exception as e:
            logger.debug(f"[Bot Load Balancer] Failed to record assignment: {e}")
            return False

    async def _dispatch(self, handle_event, bot: Bot, event: Event):
        config = _get_config()
        session = self._get_session_id(event)
        pair = False
        if config.balance_mode == "send" and session:
            primary = config.primary_bot_id_list
            mentioned = self._is_at_bot(event, bot.self_id)
            if not mentioned and any(
                self._is_at_bot(event, other) for other in get_bots() if other != bot.self_id
            ):
                return None

            raw = getattr(event, "raw_message", None) or str(getattr(event, "message", ""))
            stripped = raw.strip()
            prefix = next((p for p in self._command_start if stripped.startswith(p)), None)
            if prefix is not None and not mentioned:
                content = stripped[len(prefix):].lstrip()
                skip = any(
                    content.startswith(cmd) or stripped.startswith(cmd)
                    for cmd in config.skip_balance_commands
                )
                pair = not skip and self._should_balance(event)
            if not pair and primary and bot.self_id not in primary:
                return None
        elif config.balance_mode != "send":
            pair = self._should_balance(event)

        if pair:
            message_ids = await self._pair_event(bot, event)
            if message_ids is None:
                return None
        else:
            message_ids = {bot.self_id: getattr(event, "message_id", None)}

        token = self._delivery.set(_Delivery(bot.self_id, session, message_ids))
        try:
            return await handle_event(bot, event)
        finally:
            self._delivery.reset(token)

    @staticmethod
    def _message_for_sender(message, source_id, target_id):
        """Return None if a different account cannot safely send this message."""
        if isinstance(message, str):
            return None if "[CQ:reply" in message or "[CQ:forward" in message else message

        segments = message if isinstance(message, list) else [message]
        result = message
        for index, segment in enumerate(segments):
            is_dict = isinstance(segment, dict)
            kind = segment.get("type") if is_dict else getattr(segment, "type", None)
            if kind in (None, "node", "forward"):
                return None
            if kind != "reply":
                continue
            payload = segment.get("data") if is_dict else segment.data
            if (
                source_id is None or target_id is None
                or not isinstance(payload, dict)
                or str(payload.get("id")) != str(source_id)
            ):
                return None
            if str(source_id) == str(target_id):
                continue

            # Preserve the original reply for the caller and any explicit rejection fallback.
            new_id = str(target_id) if isinstance(payload["id"], str) else target_id
            new_data = {**payload, "id": new_id}
            if is_dict:
                replacement = {**segment, "data": new_data}
            else:
                replacement = copy(segment)
                replacement.data = new_data
            if segments is not message:
                return replacement
            if result is message:
                result = copy(message)
            result[index] = replacement
        return result

    async def _select_sender(self, bot: Bot, session: str, message):
        delivery = self._delivery.get()
        if delivery and (delivery.origin != bot.self_id or delivery.session != session):
            return bot, message

        online = get_bots()
        candidates = {
            key: other for key, other in online.items()
            if type(other) is type(bot)
            and (delivery is None or key in delivery.message_ids)
        }
        if len(candidates) < 2 or candidates.get(bot.self_id) is not bot:
            return bot, message

        if delivery is None:
            # A scheduled send has no incoming event to prove group membership.
            async def in_group(other: Bot) -> bool:
                try:
                    groups = await other.get_group_list()
                    return any(str(group["group_id"]) == session for group in groups)
                except (AdapterException, OSError, asyncio.TimeoutError, AttributeError, KeyError, TypeError):
                    return False

            verified = await asyncio.gather(*(in_group(other) for other in candidates.values()))
            candidates = {
                key: other for (key, other), ok in zip(candidates.items(), verified, strict=True) if ok
            }
            if not candidates:
                return bot, message

        selected = await get_balancer().select_bot(
            session, candidate_bots=candidates, sticky=_get_config().sticky_session
        )
        if (
            not selected or selected is bot
            or candidates.get(selected.self_id) is not selected
            or get_bots().get(selected.self_id) is not selected
        ):
            return bot, message

        ids = delivery.message_ids if delivery else {}
        outgoing = self._message_for_sender(message, ids.get(bot.self_id), ids.get(selected.self_id))
        if outgoing is None:
            return bot, message
        return selected, outgoing

    async def _send_group(self, call_api, bot: Bot, api: str, data: dict):
        session = str(data["group_id"])
        started = time.monotonic()
        sender, outgoing = bot, data.get("message")
        if _get_config().balance_mode == "send":
            try:
                sender, outgoing = await self._select_sender(bot, session, outgoing)
            except (AdapterException, OSError, asyncio.TimeoutError, RuntimeError) as exc:
                logger.warning(f"[Bot Load Balancer] Selection failed: {type(exc).__name__}")

        selected_at = time.monotonic()
        await self._record_assignment(sender.self_id, session)
        segments = outgoing if isinstance(outgoing, list) else [outgoing]
        has_image = any(
            (s.get("type") if isinstance(s, dict) else getattr(s, "type", None)) == "image"
            for s in segments
        )
        retry = False
        try:
            if sender is bot:
                return await call_api(bot, api, **data)
            logger.info(
                f"[Bot Load Balancer] Switching {api}: {bot.self_id} → {sender.self_id} for session {session}"
            )
            try:
                return await call_api(sender, api, **{**data, "message": outgoing})
            except ActionFailed as exc:
                # LLBot can report a missing self-echo after QQ accepted the message.
                reason = str(exc).lower()
                if any(key in reason for key in ("timeout", "timed out", "超时", "waitforselfecho")):
                    raise
                retry = True
                logger.warning(f"[Bot Load Balancer] {api} rejected, retrying with original bot")
                await self._record_assignment(bot.self_id, session)
                return await call_api(bot, api, **data)
        finally:
            logger.info(
                f"[Bot Load Balancer] {api} select_ms={(selected_at - started) * 1000:.1f} "
                f"api_ms={(time.monotonic() - selected_at) * 1000:.1f} "
                f"image={has_image} switched={sender is not bot} retry={retry}"
            )

    def patch_handle_event(self):
        """Patch connected bot classes' event entrypoints and send methods."""
        patched_classes = 0

        for bot in get_bots().values():
            bot_class = type(bot)
            
            # Patch handle_event
            if bot_class not in self._original_handle_event_methods:
                original_handle_event = bot_class.handle_event
                self._original_handle_event_methods[bot_class] = original_handle_event

                @functools.wraps(original_handle_event)
                async def intercepted_handle_event(
                    bot_self: Bot,
                    event: Event,
                    __original_handle_event=original_handle_event,
                ):
                    return await self._dispatch(__original_handle_event, bot_self, event)

                bot_class.handle_event = intercepted_handle_event
                patched_classes += 1
                logger.info(
                    f"[Bot Load Balancer] Patched {bot_class.__module__}.{bot_class.__name__}.handle_event"
                )
            
            # Patch call_api method to catch direct API calls
            if bot_class not in self._original_call_api_methods:
                original_call_api = bot_class.call_api
                self._original_call_api_methods[bot_class] = original_call_api
                
                @functools.wraps(original_call_api)
                async def intercepted_call_api(
                    bot_self: Bot,
                    api: str,
                    __original_call_api=original_call_api,
                    **data
                ):
                    if (
                        api in ("send_msg", "send_group_msg")
                        and data.get("message_type") != "private"
                        and data.get("group_id") is not None
                    ):
                        return await self._send_group(__original_call_api, bot_self, api, data)
                    return await __original_call_api(bot_self, api, **data)

                bot_class.call_api = intercepted_call_api
                logger.info(
                    f"[Bot Load Balancer] Patched {bot_class.__module__}.{bot_class.__name__}.call_api"
                )

        self._patched = bool(self._original_handle_event_methods)
        if patched_classes:
            logger.info("[Bot Load Balancer] Patched bot event dispatch")
        elif not self._patched:
            logger.info("[Bot Load Balancer] No connected bots available to patch yet")
        else:
            logger.debug("[Bot Load Balancer] Bot event dispatch already patched")

    def unpatch_handle_event(self):
        """Restore original bot event entrypoints and send methods."""
        if not self._patched:
            return

        for bot_class, original_handle_event in self._original_handle_event_methods.items():
            bot_class.handle_event = original_handle_event
        
        for bot_class, original_call_api in self._original_call_api_methods.items():
            bot_class.call_api = original_call_api

        self._original_handle_event_methods.clear()
        self._original_call_api_methods.clear()
        self._patched = False
        logger.info("[Bot Load Balancer] Restored bot event dispatch and send methods")

    def cleanup_disconnected_bot(self, bot_id: str):
        """Observe bot disconnects for logging/debugging."""
        logger.debug(f"[Bot Load Balancer] Observed disconnected bot {bot_id}")


_interceptor: BotEventInterceptor | None = None


def get_interceptor() -> BotEventInterceptor:
    """Get the global interceptor instance."""
    if _interceptor is None:
        raise RuntimeError(
            "BotEventInterceptor not initialized. Call init_interceptor() first."
        )
    return _interceptor


def init_interceptor():
    """Initialize the global interceptor instance"""
    global _interceptor
    _interceptor = BotEventInterceptor()
    logger.success("[Bot Load Balancer] Interceptor initialized")
