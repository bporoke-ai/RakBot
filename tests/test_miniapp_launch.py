"""Launch, stop and menu integration without Telegram or game traffic."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import classic_main as main
import classic_rakbot as rakbot
from miniapp_http import PanelError, panel_url
from miniapp_launch import parse_launch


class MiniAppIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(rakbot, "DATA", Path(folder)))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "42", "BOT_TOKEN": "test"}, clear=True))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.shared = {}
        self.app = SimpleNamespace(bot_data=self.shared, bot=AsyncMock())
        self.start = dict(action="start", batch=None, mode="slava", count=1,
                          endpoint="1.1.1.1:7777", accounts=[dict(nick="Alex_Test", source="new")])

    async def test_optional_panel_and_owner_menu(self):
        runner = AsyncMock()
        with patch.object(main, "serve", new=AsyncMock(return_value=runner)) as serve:
            await main.init_panel(self.app)
            serve.assert_not_called()
            self.assertIsNone(main.menu().inline_keyboard[0][0].web_app)
            os.environ["BOT_WEBAPP_URL"] = "https://example.org/rakbot"
            await main.init_panel(self.app)
            url = "https://example.org/rakbot/"
            self.assertEqual(main.menu().inline_keyboard[0][0].web_app.url, url)
            self.assertEqual(serve.call_args.args[:3], (url, "test", 42))
            options = self.app.bot.set_chat_menu_button.call_args.kwargs
            self.assertEqual(options["chat_id"], 42)
            self.assertEqual(options["menu_button"].web_app.url, url)
            await main.shutdown(self.app)
            runner.cleanup.assert_awaited_once()

    def test_https_only(self):
        for url in ("http://example.org", "https://a:b@example.org", "https://example.org/?token=test",
                    "https://example.org/../", "https://example.org/#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                os.environ["BOT_WEBAPP_URL"] = url
                panel_url()

    def test_launch_validation(self):
        limits = main.panel_limits()
        invalid = [
            {"mode": "admin"}, {"mode": "slava3"}, {"count": True}, {"count": 6}, {"count": 0},
            {"endpoint": "localhost:7777"}, {"endpoint": "127.0.0.1:8888"},
            {"endpoint": "1.1.1.1:0"}, {"endpoint": "1.1.1.1:65536"},
            {"mode": "existing"}, {"accounts": []},
            {"accounts": [dict(nick="../escape", source="new")]},
            {"accounts": [dict(nick="Test_Bot", source="password", password=" ")]},
            {"accounts": [dict(nick="Test_Bot", source="saved")]},
            {"accounts": [dict(nick="Test_Bot", source="new"), dict(nick="TEST_bot", source="new")],
             "count": 2},
        ]
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(PanelError):
                parse_launch({**self.start, **change}, limits)

    def test_mixed_story_saved_and_auto(self):
        rakbot.get_profile("1.1.1.1", 7777, "Existing_Player", "private")
        saved = dict(nick="Existing_Player", source="saved")
        manual = dict(nick="Third_Player", source="password", password="example")
        data = dict(self.start, count=3, accounts=[self.start["accounts"][0], saved, manual])
        accounts, ip, port, mode = parse_launch(data, main.panel_limits())
        self.assertEqual((ip, port, mode), ("1.1.1.1", 7777, "slava"))
        self.assertEqual(accounts, [("Alex_Test", "-"), ("Existing_Player", None), ("Third_Player", "example")])
        data.update(mode="existing", accounts=[saved], count=1)
        self.assertEqual(parse_launch(data, main.panel_limits())[0], [("Existing_Player", None)])
        data.update(mode="auto", accounts=[])
        self.assertIsNone(parse_launch(data, main.panel_limits())[0][0][1])
        os.environ["BOT_MAX"] = "2"
        self.assertEqual(main.panel_limits(), {"slava": 2, "existing": 1, "auto": 2})

    async def test_double_start_stale_stop_and_individual_stop(self):
        process = Mock(pid=os.getpid())
        process.poll.return_value = None
        process.terminate.side_effect = lambda: setattr(process.poll, "return_value", 0)
        status = rakbot.DATA / "status.json"
        status.write_text(json.dumps(dict(state="authenticated", in_world=True, password="private")))
        with patch.object(rakbot, "launch", return_value=(process, status)) as launch:
            first, second = await asyncio.gather(
                main.panel_action(self.shared, self.start), main.panel_action(self.shared, self.start),
                return_exceptions=True)
            self.assertTrue(first["starting"])
            self.assertIsInstance(second, PanelError)
            self.assertEqual(second.status, 409)
            await self.shared["launch_task"]
            launch.assert_called_once_with("1.1.1.1", 7777, "Alex_Test", "auto", None, None, True, quick=False)
        state = main.panel_state(self.shared)
        self.assertNotIn("private", json.dumps(state))
        self.assertTrue(state["bots"][0]["online"])
        for action in ("stop", "stop_all"):
            with self.assertRaises(PanelError):
                await main.panel_action(self.shared, dict(action=action, batch="old", id=1))
        process.terminate.assert_not_called()
        stopped = await main.panel_action(self.shared, dict(action="stop", batch=first["batch"], id=1))
        process.terminate.assert_called_once()
        self.assertFalse(stopped["bots"][0]["alive"])

    async def test_ram_guard_and_stop_all(self):
        with patch.object(main, "resource_snapshot", return_value=(0,)), patch.object(rakbot, "launch") as launch:
            first = await main.panel_action(self.shared, self.start)
            await self.shared["launch_task"]
            launch.assert_not_called()
            state = main.panel_state(self.shared)
            self.assertIn("RAM", state["note"])
            self.assertEqual(state["queued"], 0)
            await main.panel_action(self.shared, dict(action="stop_all", batch=first["batch"]))
            self.assertTrue(self.shared["stop_launch"])

    async def test_restricted_settings(self):
        for name in ("proxy", "proxy_address", "BOT_TOKEN"):
            with self.assertRaises(PanelError):
                await main.panel_action(self.shared, dict(action="settings", batch=None, name=name, enabled=True))
        state = await main.panel_action(self.shared, dict(action="settings", batch=None, name="tutorial", enabled=True))
        self.assertTrue(state["settings"]["tutorial"])
        self.assertEqual(main.load_settings(), {"tutorial": True})
