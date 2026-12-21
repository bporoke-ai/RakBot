"""Single-client diagnostic tests, with Telegram and the game client mocked."""
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import main
from story_diagnostic import SlavaDiagnostic


class DiagnosticTests(unittest.TestCase):
    def test_history_is_bounded_and_removes_raw_fields(self):
        run = SlavaDiagnostic(0)
        for index in range(250):
            status = {"state": "authenticated", "tutorial_task": "PRIVATE", "nick": "PRIVATE",
                      "character": {"position": [index, 0, 1], "chat": "PRIVATE"},
                      "story_progress": {"stage_id": "medkit_use", "unmapped": "PRIVATE"},
                      "story_medkit_result": {"slot": 5, "raw": "PRIVATE"}}
            run.observe(status, index)
            run.observe(status, index)
        report = run.report("cancelled")
        self.assertNotIn("PRIVATE", str(report))
        self.assertEqual(len(report["snapshots"]), 180)
        self.assertEqual([item["status"]["character"]["position"][0] for item in run.history],
                         list(range(20)) + list(range(90, 250)))
        self.assertIn("аптечку", report["last_task"])

    def test_idle_deadlines_and_overall_limit(self):
        run = SlavaDiagnostic(0)
        check = lambda now: run.outcome(now, stopped=False, exited=False)
        self.assertIsNone(check(119))
        self.assertEqual(check(120), "waiting_quest_timeout")
        run.observe({"story_progress": {"stage_id": "parking"}}, 122)
        self.assertIsNone(check(196))
        self.assertEqual(check(197), "stage_timeout")
        run.observe({"story_progress": {"stage_id": "enter_first"}}, 1199)
        self.assertEqual(check(1200), "timeout")

    def test_reward_and_story_completion_are_separate(self):
        run = SlavaDiagnostic(10)
        run.observe({"story_progress": {"completed": True}}, 11)
        self.assertEqual(run.outcome(11, stopped=False, exited=False), "completed")
        self.assertFalse(run.reward_verified)
        run.observe({"story_finish": dict(stage="verified", owned_case_used=True, rubles=900,
                                         award_rubles=900, verified_money_delta=900, xp=3, award_xp=3)}, 12)
        self.assertEqual(run.outcome(12, stopped=False, exited=False), "tutorial_money_verified")
        self.assertTrue(run.reward_verified)


class TelegramTestLaunch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "41",
                                                  "BOT_TUTORIAL_TEST_ENDPOINT": "1.1.1.1:7777"}, clear=True))
        self.show = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.enterContext(patch.object(main.asyncio, "to_thread", new=AsyncMock(side_effect=lambda fn, *a: fn(*a))))
        self.enterContext(patch.object(main.rakbot, "random_nick", return_value="Private_Nick"))
        self.enterContext(patch.object(main, "load_settings", return_value={}))
        self.process = Mock()
        self.process.poll.return_value = None
        self.launch = self.enterContext(patch.object(main.rakbot, "launch", return_value=(self.process, None)))
        self.stop = self.enterContext(patch.object(main, "stop_process", new_callable=AsyncMock))
        self.chat = SimpleNamespace(type="private", send_document=AsyncMock())
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=41), effective_chat=self.chat,
                                      callback_query=SimpleNamespace(data="test:slava", answer=AsyncMock()))
        self.context = SimpleNamespace(bot_data={}, user_data={})

    async def available(self):
        await main.show_settings(self.update, self.context)
        rows = self.show.await_args.kwargs["reply_markup"].inline_keyboard
        return any(b.callback_data == "test:slava" for row in rows for b in row)

    async def test_button_only_for_configured_server(self):
        self.assertTrue(await self.available())
        for value in ("", "127.0.0.1:7777", "1.1.1.1", "1.1.1.1:0", "1.1.1.1:65536",
                      "1.1.1.1:0707", "1.1.1.1:7:new", "224.0.0.1:80"):
            os.environ["BOT_TUTORIAL_TEST_ENDPOINT"] = value
            self.assertFalse(await self.available(), value)
            await main.button_callback(self.update, self.context)
            self.assertNotIn("launch_task", self.context.bot_data)
        self.launch.assert_not_called()

    async def test_reject_not_owner_group_and_running_clients(self):
        self.chat.type = "group"
        await main.button_callback(self.update, self.context)
        self.chat.type = "private"
        self.update.effective_user.id = 42
        await main.button_callback(self.update, self.context)
        self.update.effective_user.id = 41
        self.context.bot_data["bots"] = {3: {"process": self.process}}
        await main.button_callback(self.update, self.context)
        self.assertNotIn("launch_task", self.context.bot_data)
        self.launch.assert_not_called()
        self.stop.assert_not_called()

    async def test_failure_stops_one_worker_and_sends_safe_report(self):
        failure = {"state": "handshake_timeout", "failure": {"code": "handshake_timeout", "reason": "PRIVATE"}}
        with patch.object(main, "read_status", side_effect=[failure, {}]):
            await main.button_callback(self.update, self.context)
            await self.context.bot_data["launch_task"]
        self.launch.assert_called_once_with("1.1.1.1", 7777, "Private_Nick", "auto", None, None, True)
        self.stop.assert_awaited_once_with(self.context.bot_data["bots"][1])
        self.chat.send_document.assert_awaited_once()
        data = self.chat.send_document.await_args.kwargs
        self.assertEqual(data["filename"], "slava_test.json")
        report = json.load(data["document"])
        self.assertEqual(report["result"], "handshake_timeout")
        for secret in ("Private_Nick", "PRIVATE", "1.1.1.1"):
            self.assertNotIn(secret, str(report))

    async def test_stop_during_launch_still_cleans_up(self):
        def launching(*args):
            self.context.bot_data["stop_launch"] = True
            return self.process, None
        self.launch.side_effect = launching
        with patch.object(main, "read_status", return_value={}):
            await main.button_callback(self.update, self.context)
            await self.context.bot_data["launch_task"]
        self.stop.assert_awaited_once()
        self.assertEqual(json.load(self.chat.send_document.await_args.kwargs["document"])["result"], "cancelled")
