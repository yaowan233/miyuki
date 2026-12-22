import itertools
import unittest
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.onebot.v11 import (
    Adapter,
    Bot,
    GroupMessageEvent,
    Message,
    MessageSegment,
)
from nonebot.adapters.onebot.v11.event import Sender
from nonebot.matcher import matchers
from nonebot.rule import Rule

_ids = itertools.count(1)


def event(text):
    return GroupMessageEvent(
        time=1766600000,
        self_id=9999,
        post_type="message",
        message_type="group",
        sub_type="normal",
        message_id=next(_ids),
        user_id=12345,
        group_id=45678,
        message=Message(text),
        original_message=Message(text),
        raw_message=str(text),
        font=0,
        sender=Sender(user_id=12345, nickname="test", role="member"),
    )


class TsuguRoutingTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        nonebot.init(_env_file=(), driver="~fastapi+~httpx", log_level="ERROR")
        driver = nonebot.get_driver()
        if Adapter.get_name() not in nonebot.get_adapters():
            driver.register_adapter(Adapter)
        cls.bot = Bot(nonebot.get_adapter(Adapter), "9999")
        with (
            patch.object(driver.config, "command_start", {"!", "！", "/"}),
            patch.object(
                driver.config, "tsugu_search_song_aliases", {"sk", "搜歌"}, create=True
            ),
            patch.object(driver.config, "alconna_cache_message", False, create=True),
        ):
            plugin = nonebot.load_plugin("plugins.nonebot_plugin_tsugu_bangdream_bot")
        cls.tsugu = plugin.module
        cls.commands = [m for m in plugin.matcher if hasattr(m, "command")]

    async def passes(self, rule, text):
        async with AsyncExitStack() as stack:
            return await rule(self.bot, event(text), {}, stack, {})

    async def test_every_command_and_registered_shortcut_reaches_alconna(self):
        self.assertTrue(self.commands)
        for matcher in self.commands:
            cmd = matcher.command()
            original = Rule(*matcher.rule.checkers)
            shortcuts = self.tsugu.command_manager.get_shortcut(cmd)
            names = [cmd.command, *(key.replace("(.+服)", "日服") for key in shortcuts)]
            for name in names:
                for text in ("/" + name, "！" + name + " 1"):
                    with self.subTest(command=cmd.command, text=text):
                        expected = await self.passes(original, text)
                        self.assertEqual(
                            await self.passes(matcher.rule, text), expected
                        )

    async def test_shortcuts_quotes_and_mixed_messages(self):
        t = self.tsugu
        for matcher, text in (
            (t.song_search, "!sk 1"),
            (t.song_search, "！搜歌 1"),
            (t.song_search, "'/查曲' 1"),
            (t.main_server, "!日服模式"),
            (t.player_status, "日服玩家状态"),
            (t.ycm, "/有车吗"),
            (t.card_search, Message("/查卡牌 1 ") + MessageSegment.at(123)),
            (t.car_forwarding, "12345"),
            (t.car_forwarding, "123456 q2"),
        ):
            with self.subTest(text=text):
                self.assertTrue(await self.passes(matcher.rule, text))

    async def test_unrelated_text_skips_only_strict_command_parsers(self):
        with patch.object(Rule, "__call__", new_callable=AsyncMock) as check:
            check.return_value = False
            for text in ("!s 123", "！pr", "/bp+HD", "普通聊天", "123456 q2"):
                for matcher in self.commands:
                    check.reset_mock()
                    self.assertFalse(await self.passes(matcher.rule, text))
                    if matcher.command().meta.fuzzy_match:
                        check.assert_awaited_once()
                    else:
                        check.assert_not_awaited()

    async def test_binding_sessions_accept_unprefixed_replies(self):
        t = self.tsugu
        for matcher, start, text, reply in (
            (t.bind_player, "player_bind", "/绑定玩家 日服", "53128450"),
            (t.unbind_player, "player_unbind", "/解除绑定 日服", "继续"),
        ):
            async with AsyncExitStack() as stack:
                state = {}
                request = event(text)
                self.assertTrue(
                    await matcher.check_rule(self.bot, request, state, stack, {})
                )
                with patch.object(t, start, new_callable=AsyncMock) as begin:
                    await matcher().run(self.bot, request, state, stack, {})
                    begin.assert_awaited_once()
                pending = matchers[0][-1]
                stack.callback(pending.destroy)
                self.assertTrue(pending.temp)
                self.assertTrue(await self.passes(pending.rule, reply))
                self.assertTrue(
                    await pending.check_perm(self.bot, event(reply), stack, {})
                )
