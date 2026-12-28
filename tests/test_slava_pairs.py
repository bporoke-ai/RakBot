"""10×2 launches with temporary profiles and no Telegram or game traffic."""
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import classic_main as main
import classic_rakbot as rakbot
from launch_plan import saved_pairs
from miniapp_http import PanelError


class PairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(rakbot, "DATA", Path(root)))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "42"}, clear=True))
        self.enterContext(patch.object(main, "LAUNCH_INTERVAL", 0))
        self.ram = self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.fetch = self.enterContext(patch.object(main, "fetch_servers"))
        self.launch = self.enterContext(patch.object(rakbot, "launch", side_effect=self.worker))
        self.shared = {}
        self.endpoints = [(f"1.1.1.{i}", 7777) for i in range(1, 11)]
        for ip, port in reversed(self.endpoints):
            for nick in ("Mark_Test", "Alex_Test"):
                rakbot.get_profile(ip, port, nick, "test-secret")

    def worker(self, ip, port, nick, mode, password, proxy, tutorial, *, quick):
        status = rakbot.profile_path(ip, port, nick).with_name("status.json")
        status.write_text(json.dumps({"state": "authenticated", "in_world": True}))
        proc = Mock(pid=0)
        proc.poll.return_value = None
        proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
        return proc, status

    async def preview(self):
        response = await main.panel_action(self.shared, dict(action="preview_pairs", batch=None))
        return dict(action="start_pairs", batch=None, pairs=response["pairs"])

    async def test_panel_launch(self):
        rakbot.get_profile(*self.endpoints[0], "Zach_Test", "third")
        rakbot.get_profile(*self.endpoints[0], "alex_test", "duplicate")
        for nick in ("Alex_Test", "Mark_Test"):
            rakbot.get_profile("1.1.1.11", 7777, nick, "extra")
        request = await self.preview()
        self.assertNotIn("test-secret", json.dumps(request))
        self.launch.assert_not_called()
        self.assertEqual(len(request["pairs"]), 10)
        first, second = await asyncio.gather(
            main.panel_action(self.shared, request), main.panel_action(self.shared, request),
            return_exceptions=True)
        self.assertTrue(first["starting"])
        self.assertIsInstance(second, PanelError)
        await self.shared["launch_task"]
        self.assertEqual([call.args for call in self.launch.call_args_list],
                         [(ip, port, nick, "existing", None, None, True)
                          for ip, port in self.endpoints for nick in ("Alex_Test", "Mark_Test")])
        self.assertTrue(all(call.kwargs == {"quick": False} for call in self.launch.call_args_list))
        self.fetch.assert_not_called()
        state = main.panel_state(self.shared)
        self.assertNotIn("test-secret", json.dumps(state))
        self.assertEqual((state["total"], state["queued"], state["failed"]), (20, 0, 0))
        self.assertTrue(state["paired"])
        self.assertEqual(state["endpoint"], "")
        self.assertTrue(all(card["mode"] == "slava" and card["online"] for card in state["bots"]))
        self.assertEqual(Counter(card["endpoint"] for card in state["bots"]),
                         {f"{ip}:{port}": 2 for ip, port in self.endpoints})
        await main.stop_one(self.shared, 1)
        self.assertEqual(sum(card["alive"] for card in main.panel_state(self.shared)["bots"]), 19)
        await main.stop_all(self.shared)
        self.assertFalse(main.batch_running(self.shared))

    async def test_missing_or_invalid_profile_never_starts_a_partial_batch(self):
        ip, port = self.endpoints[-1]
        profile = rakbot.profile_path(ip, port, "Alex_Test")
        profile.rename(profile.with_name("pending.json"))
        rakbot.get_profile(ip, port, "MARK_test", "duplicate")
        for bad in (None, "not json", "[]", '{"ip": "1.1.1.1", "port": 7777, "nick": "Alex_Test", "password": "x"}'):
            if bad is not None:
                profile.write_text(bad)
            with self.subTest(bad=bad), self.assertRaisesRegex(PanelError, "9 из 10"):
                await self.preview()
        self.launch.assert_not_called()
        self.assertNotIn("batch", self.shared)

    async def test_limits_and_changed_selection(self):
        with patch.dict(os.environ, {"BOT_MAX": "5"}), self.assertRaisesRegex(PanelError, "BOT_MAX=20"):
            await self.preview()
        os.environ["BOT_MAX"] = "20"
        request = await self.preview()
        self.assertEqual(main.mode_limit("slava"), 5)
        for changes in ({"count": 21}, {"pairs": request["pairs"][:9]}, {"accounts": []},
                        {"pairs": [request["pairs"][0]] * 10}):
            with self.subTest(changes=changes), self.assertRaises(PanelError):
                await main.panel_action(self.shared, dict(request, **changes))
        rakbot.get_profile(*self.endpoints[-1], "Aaron_Test", "earlier")
        with self.assertRaisesRegex(PanelError, "изменился"):
            await main.panel_action(self.shared, request)
        self.launch.assert_not_called()

    async def test_chat_preview_cancel_confirm_and_replay(self):
        ctx = SimpleNamespace(user_data={}, bot_data=self.shared)
        chat = SimpleNamespace(type="private", send_message=AsyncMock(return_value=AsyncMock(text="start")))
        update = SimpleNamespace(effective_chat=chat, effective_user=SimpleNamespace(id=42))
        screen = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))

        async def click(action):
            update.callback_query = SimpleNamespace(data=action, answer=AsyncMock())
            await main.button_callback(update, ctx)

        menu = next(b for row in main.menu().inline_keyboard for b in row if b.text == "Дядя Слава 2")
        await click(menu.callback_data)
        choices = screen.call_args.kwargs["reply_markup"].inline_keyboard
        button = next(b for row in choices for b in row if "10×2" in b.text)
        await click(button.callback_data)
        self.assertIn("1.1.1.10:7777", screen.call_args.args[1])
        stale = screen.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await click("menu")
        await click(stale)
        self.launch.assert_not_called()
        await click(button.callback_data)
        confirm = screen.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await click(confirm)
        await self.shared["launch_task"]
        await click(confirm)
        self.assertEqual(self.launch.call_count, 20)
        self.assertNotIn("test-secret", str(screen.call_args_list))
        self.assertEqual(ctx.user_data, {})

    async def test_ram_guard_during_launch(self):
        self.ram.side_effect = [None, None, (0,)]
        await main.panel_action(self.shared, await self.preview())
        await self.shared["launch_task"]
        self.assertEqual(self.launch.call_count, 2)
        self.assertIn("RAM", self.shared["batch_note"])
        self.assertEqual(main.panel_state(self.shared)["queued"], 0)
        self.assertIn("Без запуска: 18", main.batch_summary(self.shared))

    async def test_changed_profile_while_running_is_not_replaced(self):
        def change_on_launch(*args, **kwargs):
            rakbot.profile_path(*self.endpoints[0], "Mark_Test").unlink()
            return self.worker(*args, **kwargs)

        self.launch.side_effect = change_on_launch
        await main.panel_action(self.shared, await self.preview())
        await self.shared["launch_task"]
        self.assertEqual(self.launch.call_count, 1)
        self.assertIn("Mark_Test", self.shared["batch_note"])
        self.assertTrue(self.shared["stop_launch"])

    async def test_login_refusal_does_not_move_bot_to_another_server(self):
        def refuse_first(*args, **kwargs):
            proc, status = self.worker(*args, **kwargs)
            if self.launch.call_count == 1:
                status.write_text(json.dumps({"state": "registration_required"}))
            return proc, status

        self.launch.side_effect = refuse_first
        await main.panel_action(self.shared, await self.preview())
        await self.shared["launch_task"]
        self.assertEqual([call.args[:2] for call in self.launch.call_args_list],
                         [server for server in self.endpoints for _ in range(2)])
        self.assertTrue(all(call.args[3] == "existing" for call in self.launch.call_args_list))
        self.assertEqual(sum(b["online"] for b in main.panel_state(self.shared)["bots"]), 19)

    async def test_stop_during_interval(self):
        paused = asyncio.Event()
        resume = asyncio.Event()

        async def wait(seconds):
            paused.set()
            await resume.wait()

        with patch.object(main, "LAUNCH_INTERVAL", 10), patch.object(asyncio, "sleep", wait):
            await main.panel_action(self.shared, await self.preview())
            await asyncio.wait_for(paused.wait(), timeout=2)
            asyncio.get_running_loop().call_soon(resume.set)
            await main.stop_all(self.shared)
        self.assertEqual(self.launch.call_count, 1)
        self.assertFalse(main.batch_running(self.shared))
        self.assertEqual(main.panel_state(self.shared)["queued"], 0)

    def test_ports_are_part_of_server_identity(self):
        rakbot.profile_path(*self.endpoints[-1], "Alex_Test").unlink()
        for nick in ("Alex_Test", "Mark_Test"):
            rakbot.get_profile("1.1.1.1", 7778, nick, "sample")
        self.assertEqual([target.port for target in saved_pairs()[:4]], [7777, 7777, 7778, 7778])
