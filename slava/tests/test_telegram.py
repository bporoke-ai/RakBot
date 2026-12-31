import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main


class StoryCompletionReport(unittest.IsolatedAsyncioTestCase):
    async def test_report_sends_individual_account_files_only_for_full_chain(self):
        def entry(nick, completed):
            return {"nick": nick, "process": SimpleNamespace(
                status_snapshot={
                    "story_chain": {"completed": completed},
                    "story_chain_completed": completed,
                    "story_reward": {"amount": 20_000} if completed else None,
                },
                account_snapshot={"nick": nick, "password": "444444"},
            )}

        entries = {1: entry("Story_Done", True), 2: entry("Story_Waiting", False),
                   3: entry("Other_Done", True), 4: entry("story_done", True)}
        progress = SimpleNamespace(chat=SimpleNamespace(type="group"), reply_document=AsyncMock())
        await main.send_story_batch_report(progress, entries, "192.0.2.1", 5125)
        progress.reply_document.assert_not_awaited()
        progress.chat.type = "private"
        await main.send_story_batch_report(progress, entries, "192.0.2.1", 5125)
        self.assertEqual(progress.reply_document.await_count, 2)
        for call in progress.reply_document.await_args_list:
            data = call.kwargs
            self.assertEqual(data["filename"], "account.json")
            self.assertTrue(data["protect_content"])
            document = json.load(data["document"])
            self.assertEqual(set(document), {"ip", "ip_port", "port", "nick", "password", "story_completed"})
            self.assertEqual(document["ip_port"], f"{document['ip']}:{document['port']}")
            self.assertTrue(document["story_completed"])
            self.assertIn(document["nick"], {"Story_Done", "Other_Done"})
            self.assertNotIn("amount", document)

    async def test_record_mirrors_story_result_into_local_profile(self):
        with TemporaryDirectory() as folder:
            status = Path(folder) / "status.json"
            profile = Path(folder) / "account.json"
            profile.write_text(json.dumps(
                {"ip": "192.0.2.1", "port": 5125, "nick": "Story_Done", "password": "444444",
                 "device_seed": "seed"}))
            process = SimpleNamespace(status_snapshot={"story_chain_completed": True})
            entry = {"nick": "Story_Done", "status": status, "process": process}
            account = main._record_story_account_result(entry, "192.0.2.1", 5125)
            self.assertEqual(account["ip_port"], "192.0.2.1:5125")
            self.assertTrue(account["story_completed"])
            saved = json.loads(profile.read_text())
            self.assertEqual(saved["device_seed"], "seed")
            self.assertEqual(saved["ip_port"], "192.0.2.1:5125")
            self.assertTrue(saved["story_completed"])

            process.status_snapshot = {}
            entry = {"nick": "Story_Done", "status": status, "process": process}
            account = main._record_story_account_result(entry, "192.0.2.1", 5125)
            self.assertFalse(account["story_completed"])
            self.assertFalse(json.loads(profile.read_text())["story_completed"])

    async def test_failed_delivery_is_not_retried_blindly(self):
        process = SimpleNamespace(
            status_snapshot={"story_chain_completed": True},
            account_snapshot={"nick": "Story_Done", "password": "444444"},
        )
        entries = {1: {"nick": "Story_Done", "process": process}}
        progress = SimpleNamespace(chat=SimpleNamespace(type="private"),
                                   reply_document=AsyncMock(side_effect=RuntimeError("offline")))
        await main.send_story_batch_report(progress, entries, "192.0.2.1", 5125)
        await main.send_story_batch_report(progress, entries, "192.0.2.1", 5125)
        self.assertEqual(progress.reply_document.await_count, 1)
        self.assertEqual(entries[1]["account_delivery"], "failed")

    async def test_batch_fallback_waits_for_clean_process_exit(self):
        process = SimpleNamespace(
            poll=lambda: None,
            status_snapshot={"story_chain_completed": True, "story_chain": {"completed": True}},
            account_snapshot={"nick": "Story_Done", "password": "444444"},
        )
        entries = {1: {"nick": "Story_Done", "process": process}}
        progress = SimpleNamespace(chat=SimpleNamespace(type="private"), reply_document=AsyncMock())
        await main.send_story_batch_report(progress, entries, "192.0.2.1", 5125)
        progress.reply_document.assert_not_awaited()
        process.poll = lambda: 0
        await main.send_story_batch_report(progress, entries, "192.0.2.1", 5125)
        progress.reply_document.assert_awaited_once()
        self.assertEqual(progress.reply_document.await_args.kwargs["filename"], "account.json")


class Launch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        env = patch.dict(os.environ, {"BOT_OWNER_ID": "7"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BOT_MAX", None)
        self.ctx = SimpleNamespace(user_data={}, bot_data={})
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=7),
            callback_query=SimpleNamespace(data="mode:slava", answer=AsyncMock()),
            message=SimpleNamespace(text=""),
            effective_chat=SimpleNamespace(type="private", send_message=AsyncMock()),
        )
        self.screen = self.mock("show_screen", AsyncMock())
        self.batch = self.mock("run_batch", AsyncMock())
        self.mock("proxy_enabled", lambda: False)
        self.mock("message_options", lambda: ([], 15))
        await main.button_callback(self.update, self.ctx)

    def mock(self, name, obj):
        p = patch.object(main, name, obj)
        self.addCleanup(p.stop)
        return p.start()

    async def enter(self, text):
        self.update.message.text = text
        await main.receive_text(self.update, self.ctx)

    async def test_wizard(self):
        # Keep this validation case bounded; unlimited-count behavior is
        # covered separately by the story-sequence tests.
        os.environ["BOT_MAX"] = "5"
        buttons = {b.callback_data: b.text for row in main.menu().inline_keyboard for b in row}
        self.assertIn("Квесты Дяди Славы", buttons["mode:slava"])
        for bad in ("8.8.8.8", "host:7777", "8.8.8.8:0", "8.8.8.8:65536", "127.0.0.1:7777"):
            await self.enter(bad)
            self.assertEqual(self.ctx.user_data["step"], "slava_endpoint")
        await self.enter("8.8.8.8:7777")
        for bad in ("0", "6", "50", "-1", "3.5", "пять", "", "1"*200):
            await self.enter(bad)
            self.assertEqual(self.ctx.user_data["step"], "slava_count")
            self.batch.assert_not_called()
        await self.enter("5")
        await self.ctx.bot_data["launch_task"]
        self.batch.assert_awaited_once()
        _, accounts, ip, port, mode, _, tutorial = self.batch.await_args.args
        self.assertEqual((ip, port, mode, tutorial), ("8.8.8.8", 7777, "auto", True))
        self.assertEqual(len(accounts), 5)
        self.assertEqual(len({n.casefold() for n, _ in accounts}), 5)
        self.assertEqual(len({n.partition("_")[2].casefold() for n, _ in accounts}), 5)
        for nick, password in accounts:
            self.assertRegex(nick, r"^[A-Za-z]+_[A-Za-z]+$")
            self.assertIsNone(password)
        self.assertEqual(self.ctx.user_data, {})
        await main.button_callback(self.update, self.ctx)
        self.assertEqual(self.ctx.user_data, {"mode": "slava", "step": "slava_endpoint"})

    async def test_owner_limit_and_cancel(self):
        os.environ["BOT_MAX"] = "2"
        await self.enter("8.8.8.8:1")
        await self.enter("3")
        self.batch.assert_not_called()
        self.update.callback_query.data = "menu"
        await main.button_callback(self.update, self.ctx)
        self.assertEqual(self.ctx.user_data, {})
        await self.enter("1")
        self.batch.assert_not_called()

    async def test_one(self):
        os.environ["BOT_MAX"] = "1"
        await self.enter("8.8.8.8:65535")
        await self.enter("6")
        self.batch.assert_not_called()
        await self.enter("1")
        await self.ctx.bot_data["launch_task"]
        self.assertEqual(len(self.batch.await_args.args[1]), 1)


class StoryNickRetry(unittest.IsolatedAsyncioTestCase):
    async def test_conflict_regenerates_full_nick_in_the_same_slot(self):
        for streams in (1, 2):
            with self.subTest(streams=streams):
                await self.run_conflict(streams)

    async def run_conflict(self, streams):
        shared = {"bots": {}, "stop_launch": False}
        attempts = []

        def fake_launch(ip, port, nick, mode, password, proxy, tutorial):
            attempts.append(nick)
            state = "nickname_taken" if len(attempts) == 1 else "submitted"
            proc = SimpleNamespace(poll=lambda: None, state=state)
            return proc, Path(f"/unused/{nick}/status.json")

        def read_state_info(entry):
            state = entry["process"].state
            if state == "submitted":
                shared["stop_launch"] = True
            return {"state": state, "in_world": state == "submitted"}

        async def stop(entry):
            entry["process"].poll = lambda: 1
            entry["process"].state = "stopped"

        with TemporaryDirectory() as folder, patch.object(main.rakbot, "DATA", Path(folder)), \
                patch.object(main.rakbot, "random_story_nick", return_value="Sasha_Regehenov") as story_nick, \
                patch.object(main.rakbot, "launch", side_effect=fake_launch), \
                patch.object(main, "read_state_info", side_effect=read_state_info), \
                patch.object(main, "stop_process", side_effect=stop), \
                patch.object(main, "batch_launch_concurrency", return_value=streams), \
                patch.object(main, "CBT2_WAVE_COOLDOWN_SEC", 0), \
                patch.object(main, "batch_summary", return_value=""), \
                patch.object(main, "resource_snapshot", return_value=None), \
                patch.object(main.brversion, "is_direct_only_endpoint", return_value=True), \
                patch.object(main.asyncio, "sleep", new_callable=AsyncMock):
            progress = SimpleNamespace(text="", edit_text=AsyncMock())
            await main.run_batch(shared, [("Ivan_Ivanov", None)], "192.0.2.1", 7777, "auto", progress, True)

        self.assertEqual(len(attempts), 2)
        self.assertNotEqual(attempts[0], attempts[1])
        # Regeneration is a completely new Name_Surname, not the same first
        # name with another surname (no Ivan_Petrov -> Ivan_Ivanov repeats).
        self.assertEqual(attempts[1], "Sasha_Regehenov")
        self.assertNotIn("first_name", story_nick.call_args.kwargs)
        self.assertEqual(list(shared["bots"]), [1])
        self.assertEqual(shared["bots"][1]["nick"], attempts[1])
        self.assertTrue(shared["bots"][1]["account_ready"])
