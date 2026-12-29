"""Offline checks for SLAVA REG: manual IP:port, Nick_Surname + password per existing account, 1-5 bots.

No Telegram traffic and no game connections: the launcher, state reads and proxy picks are patched.
"""
import asyncio
import os
import pathlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import main  # noqa: E402
import rakbot  # noqa: E402

SERVER = ("80.66.82.19", 7030)


class SlavaRegTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(rakbot, "DATA", Path(tmp.name)))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "41"}, clear=True))
        self.send = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "proxy_enabled", return_value=False))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.ctx = SimpleNamespace(user_data={}, bot_data={}, args=[])
        self.progress = SimpleNamespace(text="start", edit_text=AsyncMock())
        chat = SimpleNamespace(type="private", send_message=AsyncMock(return_value=self.progress))
        msg = SimpleNamespace(text="", delete=AsyncMock())
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=41), effective_chat=chat,
                                      effective_message=msg, message=msg, callback_query=None)
        self.data = self.ctx.user_data

    async def button(self, action):
        query = SimpleNamespace(data=action, answer=AsyncMock())
        self.update.callback_query = query
        await main.button_callback(self.update, self.ctx)
        self.update.callback_query = None

    async def write(self, *values):
        for value in values:
            self.update.message.text = value
            await main.receive_text(self.update, self.ctx)

    def sent_text(self):
        # Only the text payloads: the update object passed as the first argument holds the typed message.
        texts = [str(c.args[1]) for c in self.send.call_args_list if len(c.args) > 1]
        texts += [str(c.args[0]) for c in self.progress.edit_text.call_args_list if c.args]
        texts += [str(c.args[0]) for c in self.update.effective_chat.send_message.call_args_list if c.args]
        return "\n".join(texts)

    async def test_menu_offers_slava_reg(self):
        callbacks = [b.callback_data for row in main.menu().inline_keyboard for b in row]
        self.assertIn("mode:slava_reg", callbacks)
        self.assertIn("mode:slava", callbacks)

    async def test_manual_nick_and_password_for_each_account(self):
        await self.button("mode:slava_reg")
        self.assertEqual(self.data["step"], "slava_reg_endpoint")
        await self.write("80.66.82.19:7030")
        self.assertEqual(self.data["step"], "slava_reg_count")
        await self.write("2")
        self.assertEqual(self.data["step"], "slava_reg_nick")
        await self.write("Ivan_Petrov")
        self.assertEqual(self.data["step"], "slava_reg_password")
        await self.write("first-pass")
        self.assertEqual(self.data["step"], "slava_reg_nick")
        await self.write("Oleg_Smirnov", "second-pass")
        self.assertNotIn("step", self.data)
        self.assertEqual(self.update.message.delete.await_count, 2)
        self.assertNotIn("first-pass", self.sent_text())
        self.assertNotIn("second-pass", self.sent_text())

    async def test_launch_uses_existing_login_with_typed_passwords(self):
        proc = Mock()
        proc.poll.return_value = 0
        path = rakbot.DATA / "status.json"
        with (patch.object(rakbot, "launch", return_value=(proc, path)) as launch,
              patch.object(main, "read_state", return_value="stopped"),
              patch.object(main, "bot_launch_gap_sec", return_value=0),
              patch.object(main, "pick_proxy", return_value={"address": None, "label": "своё IP"})):
            await self.button("mode:slava_reg")
            await self.write("80.66.82.19:7030", "2", "Ivan_Petrov", "first-pass",
                             "Oleg_Smirnov", "second-pass")
            await self.ctx.bot_data["launch_task"]
        self.assertEqual(launch.call_count, 2)
        calls = [c.args for c in launch.call_args_list]
        self.assertEqual(calls[0], (*SERVER, "Ivan_Petrov", "existing", "first-pass", None, True))
        self.assertEqual(calls[1], (*SERVER, "Oleg_Smirnov", "existing", "second-pass", None, True))
        self.assertTrue(all(args[3] != "auto" and args[4] != "444444" for args in calls))
        self.assertEqual(self.ctx.bot_data["batch_total"], 2)
        self.assertNotIn("first-pass", self.sent_text())

    async def test_run_batch_gets_existing_mode_and_quest_flag(self):
        with patch.object(main, "run_batch", new_callable=AsyncMock) as run:
            await self.button("mode:slava_reg")
            await self.write("80.66.82.19:7030", "1", "Ivan_Petrov", "only-pass")
            await self.ctx.bot_data["launch_task"]
        run.assert_awaited_once()
        args = run.await_args.args
        self.assertEqual(args[1], [("Ivan_Petrov", "only-pass")])
        self.assertEqual(args[2:5], ("80.66.82.19", 7030, "existing"))
        self.assertIs(args[6], True)

    async def test_endpoint_needs_public_ip_and_port(self):
        await self.button("mode:slava_reg")
        for bad in ("80.66.82.19", "80.66.82.19:70000", "80.66.82.19:abc", "10.0.0.5:7030", "not-an-ip:7030"):
            await self.write(bad)
            self.assertEqual(self.data["step"], "slava_reg_endpoint", bad)

    async def test_count_is_limited_to_five_or_bot_max(self):
        await self.button("mode:slava_reg")
        await self.write("80.66.82.19:7030")
        for bad in ("0", "6", "-1", "two"):
            await self.write(bad)
            self.assertEqual(self.data["step"], "slava_reg_count", bad)
        with patch.dict(os.environ, {"BOT_MAX": "2"}):
            await self.write("3")
            self.assertEqual(self.data["step"], "slava_reg_count")
            await self.write("2")
            self.assertEqual(self.data["step"], "slava_reg_nick")

    async def test_nick_format_and_duplicates_rejected(self):
        await self.button("mode:slava_reg")
        await self.write("80.66.82.19:7030", "2")
        for bad in ("BadNick", "Ivan-Petrov", "Aaa_Bbb_Ccc", "Ivan_", "A" * 33):
            await self.write(bad)
            self.assertEqual(self.data["step"], "slava_reg_nick", bad)
        await self.write("Ivan_Petrov", "pass-one")
        await self.write("ivan_petrov")
        self.assertEqual(self.data["step"], "slava_reg_nick")
        self.assertEqual(self.data["accounts"], [("Ivan_Petrov", "pass-one")])

    async def test_password_rules(self):
        await self.button("mode:slava_reg")
        await self.write("80.66.82.19:7030", "1", "Ivan_Petrov")
        for bad in ("-", "   ", "x" * 129):
            await self.write(bad)
            self.assertEqual(self.data["step"], "slava_reg_password", bad[:5])
            self.assertEqual(self.data["accounts"], [])
        self.assertGreaterEqual(self.update.message.delete.await_count, 3)

    async def test_incomplete_form_never_launches(self):
        await self.button("mode:slava_reg")
        await self.write("80.66.82.19:7030", "2", "Ivan_Petrov", "pw")
        self.assertNotIn("launch_task", self.ctx.bot_data)
        self.assertEqual(self.data["accounts"], [("Ivan_Petrov", "pw")])
        self.assertEqual(self.data["step"], "slava_reg_nick")

    def test_menu_text_is_not_random_generation(self):
        self.assertNotIn("random_story_nick", Path(main.__file__).read_text(encoding="utf-8")
                         .split("async def receive_slava_reg", 1)[1].split("def parse_server_endpoint", 1)[0])


if __name__ == "__main__":
    unittest.main()
