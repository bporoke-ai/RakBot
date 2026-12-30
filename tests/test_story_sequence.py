"""Offline regressions for the explicit sequential Story compatibility mode."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # noqa: E402


class SequenceProc:
    """A controllable worker handle with independent connection/story status."""

    def __init__(self, nick):
        self.nick = nick
        self.alive = True
        self.returncode = 0
        self.pid = 0
        self.state_snapshot = {"state": "authenticated", "in_world": True}
        self.status_snapshot = {
            "state": "authenticated", "in_world": True, "tutorial": "running",
        }

    def poll(self):
        return None if self.alive else self.returncode


class Progress:
    def __init__(self):
        self.text = "start"
        self.edits = []
        self.chat = SimpleNamespace(type="private")
        self.reply_document = AsyncMock()

    async def edit_text(self, text):
        self.text = text
        self.edits.append(text)


class StorySequenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "41"}, clear=True))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.enterContext(patch.object(main, "proxy_enabled", return_value=False))
        self.enterContext(patch.object(main, "pick_proxy", return_value={"address": None, "label": "своё IP"}))
        self.enterContext(patch.object(main, "bot_launch_gap_sec", return_value=0))
        self.enterContext(patch.object(main, "SLAVA_REG_POLL_SEC", 0.005))
        self.enterContext(patch.object(main, "SLAVA_REG_ACCOUNT_TIMEOUT_SEC", 2))
        self.enterContext(patch.object(main, "send_story_batch_report", new_callable=AsyncMock))
        self.launches = []
        self.events = []
        self.procs = {}
        self.progress = Progress()
        self.lock = threading.Lock()

        def launch(ip, port, nick, mode, password, proxy, tutorial, **kwargs):
            proc = SequenceProc(nick)
            proc.account_snapshot = {"ip": ip, "port": port, "nick": nick, "password": password}
            with self.lock:
                self.launches.append(nick)
                self.events.append(("launch", nick))
                self.procs[nick] = proc
            return proc, self.root / f"{nick}.status.json"

        self.enterContext(patch.object(main.rakbot, "launch", side_effect=launch))

        async def stop(entry):
            with self.lock:
                self.events.append(("stop", entry["nick"]))
            entry["process"].alive = False

        self.enterContext(patch.object(main, "stop_process", side_effect=stop))

    def launched(self):
        with self.lock:
            return list(self.launches)

    def events_list(self):
        with self.lock:
            return list(self.events)

    async def wait_until(self, predicate, timeout=2):
        async def wait():
            while not predicate():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(wait(), timeout)

    def start(self, count=2):
        accounts = [(f"Bot{i}_Test", f"pass{i}") for i in range(1, count + 1)]
        shared = {"bots": {}, "stop_launch": False, "batch_total": count, "batch_attempted": 0}
        task = asyncio.create_task(
            main.run_batch(shared, accounts, "80.66.82.51", 5125, "existing", self.progress, True,
                           sequential_finish=True)
        )
        return shared, task

    def complete(self, nick, kind="chain"):
        """Publish either the intro markers or the explicit full-chain marker."""
        proc = self.procs[nick]
        if kind == "tutorial":
            proc.status_snapshot["tutorial"] = "completed"
        elif kind == "progress":
            proc.status_snapshot["story_progress"] = {"completed": True}
        elif kind == "reward":
            proc.status_snapshot["story_reward"] = {"amount": 20000}
        elif kind == "chain":
            proc.status_snapshot["story_chain"] = {"completed": True, "completed_at": 123.0}
            proc.status_snapshot["story_chain_completed"] = True
            proc.status_snapshot["tutorial"] = "completed"
        else:
            raise ValueError(kind)

    def finish(self, nick):
        """Exit only after the worker has published its final status."""
        self.procs[nick].alive = False
        self.procs[nick].returncode = 0

    async def test_next_nick_waits_for_full_chain_and_actual_process_exit(self):
        shared, task = self.start(3)
        await self.wait_until(lambda: len(self.launched()) == 1)
        await self.wait_until(lambda: shared["bots"].get(1, {}).get("entered") is True)
        await asyncio.sleep(0.05)
        self.assertEqual(self.launched(), ["Bot1_Test"])
        self.assertTrue(self.procs["Bot1_Test"].alive)

        # Intro/reward markers are deliberately not a full-chain confirmation.
        self.complete("Bot1_Test", kind="progress")
        await asyncio.sleep(0.05)
        self.assertEqual(self.launched(), ["Bot1_Test"])

        # The full chain can be confirmed while the socket is still closing,
        # but the next account must wait for the real process exit.
        self.complete("Bot1_Test", kind="chain")
        await asyncio.sleep(0.05)
        self.assertEqual(self.launched(), ["Bot1_Test"])
        self.assertTrue(self.procs["Bot1_Test"].alive)
        self.assertNotIn(("stop", "Bot1_Test"), self.events_list())
        self.finish("Bot1_Test")
        await self.wait_until(lambda: len(self.launched()) == 2)
        self.assertEqual(self.launched(), ["Bot1_Test", "Bot2_Test"])
        self.assertFalse(self.procs["Bot1_Test"].alive)

        self.complete("Bot2_Test", kind="chain")
        self.finish("Bot2_Test")
        await self.wait_until(lambda: len(self.launched()) == 3)
        self.complete("Bot3_Test", kind="chain")
        self.finish("Bot3_Test")
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.launched(), ["Bot1_Test", "Bot2_Test", "Bot3_Test"])
        self.assertEqual(shared["batch_total"], 3)
        documents = [call.kwargs for call in self.progress.reply_document.await_args_list]
        self.assertEqual(len(documents), 3)
        self.assertEqual([item["filename"] for item in documents], ["account.json"] * 3)
        self.assertTrue(all(item["protect_content"] for item in documents))
        self.assertEqual([json.load(item["document"])["nick"] for item in documents],
                         ["Bot1_Test", "Bot2_Test", "Bot3_Test"])

    async def test_last_completion_waits_for_process_exit(self):
        shared, task = self.start(1)
        await self.wait_until(lambda: shared["bots"].get(1, {}).get("entered") is True)
        self.complete("Bot1_Test", kind="chain")
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        self.assertTrue(self.procs["Bot1_Test"].alive)
        self.finish("Bot1_Test")
        await asyncio.wait_for(task, 2)
        self.assertTrue(shared["batch_queue_settled"])
        self.assertFalse(self.procs["Bot1_Test"].alive)

    async def test_normal_exit_without_completion_never_releases_next_nick(self):
        shared, task = self.start()
        await self.wait_until(lambda: shared["bots"].get(1, {}).get("entered") is True)
        proc = self.procs["Bot1_Test"]
        # A clean process exit is not a story-completion signal.
        proc.alive = False
        proc.returncode = 0
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.launched(), ["Bot1_Test"])
        self.assertNotIn("Bot2_Test", self.procs)
        self.assertTrue(shared["batch_queue_settled"])

    async def test_failed_story_status_stops_queue(self):
        shared, task = self.start()
        await self.wait_until(lambda: shared["bots"].get(1, {}).get("entered") is True)
        self.procs["Bot1_Test"].status_snapshot["tutorial"] = "failed"
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.launched(), ["Bot1_Test"])
        self.assertFalse(self.procs["Bot1_Test"].alive)
        self.assertNotIn("Bot2_Test", self.procs)

    async def test_timeout_is_not_completion_and_stops_queue(self):
        with patch.object(main, "SLAVA_REG_ACCOUNT_TIMEOUT_SEC", 0):
            shared, task = self.start()
            await asyncio.wait_for(task, 2)
        self.assertEqual(self.launched(), ["Bot1_Test"])
        self.assertNotIn("Bot2_Test", self.procs)
        self.assertTrue(shared["bots"][1]["quest_timeout"])

    async def test_authenticated_and_in_world_are_not_completion(self):
        proc = SequenceProc("Bot1_Test")
        entry = {"process": proc, "status": self.root / "missing.json", "entered": True}
        proc.alive = False
        proc.returncode = 0
        self.assertFalse(main.story_account_completed(entry))
        proc.status_snapshot = {"state": "authenticated", "in_world": True, "tutorial": "running",
                                "story_reward": "completed"}
        self.assertFalse(main.story_account_completed(entry))
        proc.status_snapshot["story_reward"] = {}
        self.assertFalse(main.story_account_completed(entry))
        proc.status_snapshot["story_progress"] = {"completed": True}
        self.assertFalse(main.story_account_completed(entry))
        proc.status_snapshot["story_chain"] = {"completed": True}
        self.assertTrue(main.story_account_completed(entry))

    async def test_pre_entry_failure_stops_queue(self):
        with patch.object(main, "read_state", return_value="auth_password_rejected"):
            shared, task = self.start()
            await asyncio.wait_for(task, 2)
        self.assertEqual(self.launched(), ["Bot1_Test"])
        self.assertNotIn("Bot2_Test", self.procs)
        self.assertTrue(shared["batch_queue_settled"])

    async def test_launch_error_stops_queue(self):
        with patch.object(main.rakbot, "launch", side_effect=OSError("offline")) as launch:
            shared, task = self.start()
            await asyncio.wait_for(task, 2)
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(self.launched(), [])
        self.assertTrue(shared["batch_queue_settled"])

    async def test_count_input_has_no_fixed_thirty_account_cap(self):
        context = SimpleNamespace(user_data={
            "step": "slava_count", "mode": "slava", "ip": "80.66.82.51", "port": 5125,
        })
        update = SimpleNamespace()
        with patch.object(main, "show_screen", new_callable=AsyncMock), \
                patch.object(main, "advance_after_port", new_callable=AsyncMock) as advance:
            await main.receive_slava(update, context, "31")
            self.assertEqual(context.user_data["count"], 31)
            advance.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
