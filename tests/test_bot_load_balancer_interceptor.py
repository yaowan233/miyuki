import asyncio
import importlib
import unittest
from unittest.mock import patch

import nonebot
from nonebot.adapters.onebot.v11 import ActionFailed, Message, MessageSegment

nonebot.init()

interceptor_module = importlib.import_module(
    "plugins.nonebot_plugin_bot_load_balancer.interceptor"
)
ScopedConfig = importlib.import_module(
    "plugins.nonebot_plugin_bot_load_balancer.config"
).ScopedConfig


class FakeBot:
    def __init__(self, self_id: str, handled_by: list[str], sent_by: list[str]):
        self.self_id = self_id
        self._handled_by = handled_by
        self._sent_by = sent_by
        self.calls = []
        self.member_queries = []
        self.groups = []
        self.failure = None

    async def handle_event(self, event):
        self._handled_by.append(self.self_id)
        if hasattr(event, "respond"):
            return await event.respond(self, event)
        if not hasattr(event, "group_id"):
            await self.call_api(
                "send_private_msg",
                user_id=event.get_user_id(),
                message="reply",
            )

    async def send(self, event, message, **kwargs):
        return None

    async def call_api(self, api: str, **data):
        self._sent_by.append(self.self_id)
        self.calls.append((api, data))
        if self.failure:
            raise self.failure
        return {"message_id": 123}

    async def get_group_member_list(self, group_id):
        self.member_queries.append(group_id)
        return []

    async def get_group_list(self):
        return [{"group_id": group_id} for group_id in self.groups]


class FakeBalancer:
    async def select_bot(self, session_id, candidate_bots, sticky):
        return candidate_bots["1001"]


class FakePrivateMessageEvent:
    raw_message = "hello"
    to_me = True

    def get_type(self) -> str:
        return "message"

    def get_user_id(self) -> str:
        return "42"


class FakeGroupMessageEvent(FakePrivateMessageEvent):
    group_id = 7
    raw_message = "/ping"
    to_me = False


class BotEventInterceptorTest(unittest.TestCase):
    def handle_same_event_on_both_bots(self, event_type, config):
        async def run_test():
            handled_by: list[str] = []
            sent_by: list[str] = []
            bots = {
                "1001": FakeBot("1001", handled_by, sent_by),
                "1002": FakeBot("1002", handled_by, sent_by),
            }

            with (
                patch.object(interceptor_module, "get_bots", return_value=bots),
                patch.object(interceptor_module, "_get_config", return_value=config),
                patch.object(
                    interceptor_module, "get_balancer", return_value=FakeBalancer()
                ),
            ):
                interceptor = interceptor_module.BotEventInterceptor()
                interceptor._event_pair_wait = 0
                interceptor.patch_handle_event()

                try:
                    await asyncio.gather(
                        bots["1001"].handle_event(event_type()),
                        bots["1002"].handle_event(event_type()),
                    )
                finally:
                    interceptor.unpatch_handle_event()

            return sorted(handled_by), sorted(sent_by)

        return asyncio.run(run_test())

    def test_private_messages_are_handled_by_each_receiving_bot(self):
        config = ScopedConfig(
            balance_mode="send",
            primary_bot_ids="1001",
            skip_balance_commands=[],
        )

        handled_by, sent_by = self.handle_same_event_on_both_bots(
            FakePrivateMessageEvent, config
        )

        self.assertEqual(handled_by, ["1001", "1002"])
        self.assertEqual(sent_by, ["1001", "1002"])

    def test_group_commands_are_still_distributed(self):
        config = ScopedConfig(balance_mode="send", skip_balance_commands=[])

        handled_by, sent_by = self.handle_same_event_on_both_bots(
            FakeGroupMessageEvent, config
        )

        self.assertEqual(handled_by, ["1001"])
        self.assertEqual(sent_by, [])


class SendRoutingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.handled = []
        self.sent = []
        self.a = FakeBot("1001", self.handled, self.sent)
        self.b = FakeBot("1002", self.handled, self.sent)
        self.bots = {bot.self_id: bot for bot in (self.a, self.b)}
        self.config = ScopedConfig(balance_mode="send", skip_balance_commands=[])
        self.assignments = []
        for name, value in (
            ("get_bots", self.bots),
            ("_get_config", self.config),
            ("get_balancer", self),
        ):
            p = patch.object(interceptor_module, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.interceptor = interceptor_module.BotEventInterceptor()
        self.interceptor._event_pair_wait = 0
        self.interceptor.patch_handle_event()
        self.addCleanup(self.interceptor.unpatch_handle_event)

    async def select_bot(self, session_id, candidate_bots, sticky):
        # Prefer A for handling and B for sending whenever both are eligible.
        return candidate_bots.get("1001" if sticky else "1002") or next(
            iter(candidate_bots.values())
        )

    async def record_assignment(self, bot_id, session_id):
        self.assignments.append((bot_id, session_id))

    def event(self, respond, message_id=11, group_id=7):
        event = FakeGroupMessageEvent()
        event.respond = respond
        event.message_id = message_id
        event.group_id = group_id
        return event

    async def both_receive(self, respond):
        return await asyncio.gather(
            self.a.handle_event(self.event(respond, 11)),
            self.b.handle_event(self.event(respond, 22)),
        )

    async def test_only_receiving_bot_can_reply_even_if_member_api_returns_empty(self):
        async def respond(bot, event):
            await bot.call_api("send_msg", group_id=event.group_id, message="ok")

        await self.a.handle_event(self.event(respond))
        self.assertEqual(self.sent, ["1001"])
        self.assertEqual(self.a.member_queries + self.b.member_queries, [])

    async def test_paired_reply_uses_senders_id_without_mutating_original(self):
        message = Message(MessageSegment.reply(11)) + MessageSegment.image("file:///example.png")

        async def respond(bot, event):
            return await bot.call_api("send_msg", group_id=event.group_id, message=message)

        results = await self.both_receive(respond)
        self.assertEqual(self.handled, ["1001"])
        self.assertEqual(self.sent, ["1002"])
        self.assertEqual(results[0], {"message_id": 123})
        outbound = self.b.calls[0][1]["message"]
        self.assertEqual(outbound[0].data["id"], "22")
        self.assertEqual(outbound[1], message[1])
        self.assertEqual(message[0].data["id"], "11")
        self.assertEqual(self.a.member_queries + self.b.member_queries, [])

    async def test_unrelated_quote_and_private_or_cross_group_sends_stay_on_origin(self):
        async def respond(bot, event):
            for message in (MessageSegment.reply(999), "[CQ:reply,id=999]ok"):
                await bot.call_api("send_group_msg", group_id=7, message=message)
            await bot.call_api("send_private_msg", user_id=42, message="private")
            await bot.call_api("send_group_msg", group_id=9, message="other group")

        await self.both_receive(respond)
        self.assertEqual(self.sent, ["1001"] * 4)
        self.assertEqual(self.assignments[-1], ("1001", "9"))

    async def test_concurrent_group_handlers_do_not_share_context(self):
        first_ready = asyncio.Event()
        second_ready = asyncio.Event()
        sent = asyncio.Event()

        async def first(bot, event):
            first_ready.set()
            await second_ready.wait()
            await bot.call_api("send_group_msg", group_id=7, message="first")
            sent.set()

        async def second(bot, event):
            second_ready.set()
            await sent.wait()
            await bot.call_api("send_group_msg", group_id=8, message="second")

        task = asyncio.create_task(self.a.handle_event(self.event(first)))
        await first_ready.wait()
        await asyncio.gather(task, self.a.handle_event(self.event(second, group_id=8)))
        self.assertEqual(self.assignments, [("1001", "7"), ("1001", "8")])

    async def test_proactive_message_requires_confirmed_membership(self):
        self.a.groups = [7]
        self.b.groups = [9]
        await self.a.call_api("send_group_msg", group_id=7, message="hello")
        self.b.groups.append(7)
        await self.a.call_api("send_group_msg", group_id=7, message="hello")
        self.assertEqual(self.sent, ["1001", "1002"])

    async def test_timeout_does_not_resend_a_potentially_delivered_reply(self):
        self.b.failure = asyncio.TimeoutError()

        async def respond(bot, event):
            await bot.call_api("send_msg", group_id=7, message="ok")

        with self.assertRaises(asyncio.TimeoutError):
            await self.both_receive(respond)
        self.assertEqual(self.sent, ["1002"])

    async def test_explicit_rejection_retries_with_original_quote(self):
        self.b.failure = ActionFailed(retcode=1200)
        message = [{"type": "reply", "data": {"id": 11}}]

        async def respond(bot, event):
            await bot.call_api("send_group_msg", group_id=7, message=message)

        await self.both_receive(respond)
        self.assertEqual(self.sent, ["1002", "1001"])
        self.assertEqual(self.b.calls[0][1]["message"][0]["data"]["id"], 22)
        self.assertEqual(self.a.calls[0][1]["message"][0]["data"]["id"], 11)

    async def test_missing_partner_quote_stays_on_original_bot(self):
        async def respond(bot, event):
            await bot.call_api("send_msg", group_id=7, message=MessageSegment.reply(11))

        await asyncio.gather(
            self.a.handle_event(self.event(respond)),
            self.b.handle_event(self.event(respond, message_id=None)),
        )
        self.assertEqual(self.sent, ["1001"])

    async def test_event_mode_does_not_switch_again_at_send(self):
        self.config.balance_mode = "event"

        async def respond(bot, event):
            await bot.call_api("send_group_msg", group_id=7, message="ok")

        await self.both_receive(respond)
        self.assertEqual(self.handled, ["1001"])
        self.assertEqual(self.sent, ["1001"])

    async def test_primary_handles_while_other_receiver_can_still_send(self):
        self.config.primary_bot_ids = "1001"

        async def respond(bot, event):
            await bot.call_api("send_msg", group_id=7, message="ok")

        await self.both_receive(respond)
        self.assertEqual(self.handled, ["1001"])
        self.assertEqual(self.sent, ["1002"])

    async def test_self_echo_timeout_does_not_send_twice(self):
        self.b.failure = ActionFailed(retcode=1200, message="waitForSelfEcho timeout")

        async def respond(bot, event):
            await bot.call_api("send_msg", group_id=7, message="ok")

        with self.assertRaises(ActionFailed):
            await self.both_receive(respond)
        self.assertEqual(self.sent, ["1002"])

    async def test_secondary_only_does_not_suppress_late_primary(self):
        self.config.primary_bot_ids = "1001"
        await self.b.handle_event(FakeGroupMessageEvent())
        await self.a.handle_event(FakeGroupMessageEvent())
        self.assertEqual(self.handled, ["1001"])

    async def test_single_group_selection_preserves_other_online_bots_cooldown(self):
        module = importlib.import_module("plugins.nonebot_plugin_bot_load_balancer.balancer")
        balancer = module.BotLoadBalancer()
        with (
            patch.object(module, "_get_config", return_value=self.config),
            patch.object(module, "get_bots", return_value=self.bots),
        ):
            await balancer.record_assignment("1001", "7")
            await balancer.select_bot("8", {"1002": self.b})
            selected = await balancer.select_bot("9", self.bots)
        self.assertIs(selected, self.b)

    async def test_duplicate_from_same_account_does_not_strand_first_waiter(self):
        await asyncio.wait_for(
            asyncio.gather(
                self.a.handle_event(FakeGroupMessageEvent()),
                self.a.handle_event(FakeGroupMessageEvent()),
            ),
            timeout=0.5,
        )
        self.assertEqual(self.handled, ["1001"])
