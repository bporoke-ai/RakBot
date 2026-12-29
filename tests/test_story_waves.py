"""Offline regression tests for five-account Uncle Slav story waves."""
import asyncio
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


class WaveProc:
    def __init__(self, nick):
        self.nick = nick
        self.alive = True
        self.returncode = 0
        self.pid = 0
        self.state_snapshot = {"state": "authenticated", "in_world": True}
        self.status_snapshot = {"state": "authenticated", "in_world": True, "tutorial": "running"}

    def poll(self):
        return None if self.alive else self.returncode


class Progress:
    def __init__(self):
        self.text = "start"
        self.edits = []

    async def edit_text(self, text):
        self.text = text
        self.edits.append(text)


class StoryWaveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "41"}, clear=True))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.enterContext(patch.object(main, "proxy_enabled", return_value=False))
        self.enterContext(patch.object(main, "CBT2_WAVE_COOLDOWN_SEC", 0))
        self.enterContext(patch.object(main, "CBT2_WAVE_STAGGER_SEC", 0))
        self.enterContext(patch.object(main, "STORY_WAVE_POLL_SEC", 0.01))
        self.enterContext(patch.object(main, "send_story_batch_report", new_callable=AsyncMock))
        self.launches = []
        self.procs = {}
        self.lock = threading.Lock()

        def launch(ip, port, nick, mode, password, proxy, tutorial, **kwargs):
            proc = WaveProc(nick)
            with self.lock:
                self.launches.append(nick)
                self.procs[nick] = proc
            return proc, self.root / f"{nick}.status.json"

        self.enterContext(patch.object(main.rakbot, "launch", side_effect=launch))

        async def stop(entry):
            entry["process"].alive = False

        self.enterContext(patch.object(main, "stop_process", side_effect=stop))

    def complete(self, nick):
        proc = self.procs[nick]
        proc.status_snapshot["tutorial"] = "completed"
        proc.state_snapshot["state"] = "stopped"
        proc.alive = False

    def launched(self):
        with self.lock:
            return list(self.launches)

    async def wait_launches(self, count, timeout=2):
        async def wait():
            while len(self.launched()) < count:
                await asyncio.sleep(0.005)

        await asyncio.wait_for(wait(), timeout)

    def start(self, count):
        accounts = [(f"Bot{i}_Test", f"pass{i}") for i in range(1, count + 1)]
        shared = {"bots": {}, "stop_launch": False, "batch_total": count, "batch_attempted": 0}
        task = asyncio.create_task(
            main.run_batch(shared, accounts, "80.66.82.51", 5125, "existing", Progress(), True)
        )
        return shared, task

    async def test_next_five_wait_for_every_member_of_current_five(self):
        shared, task = self.start(6)
        await self.wait_launches(5)
        self.assertEqual(self.launched(), [f"Bot{i}_Test" for i in range(1, 6)])
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.launched()), 5)

        for i in range(1, 5):
            self.complete(f"Bot{i}_Test")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.launched()), 5, "one unfinished member must hold the barrier")

        self.complete("Bot5_Test")
        await self.wait_launches(6)
        self.complete("Bot6_Test")
        await asyncio.wait_for(task, 2)
        self.assertEqual(shared["batch_total"], 6)

    async def test_completed_clients_release_wave_without_waiting_for_exit(self):
        shared, task = self.start(6)
        await self.wait_launches(5)
        # A confirmed quest is enough to release the barrier; the client may
        # still be shutting down and must not hold the next wave's IP slot.
        for i in range(1, 6):
            self.procs[f"Bot{i}_Test"].status_snapshot["tutorial"] = "completed"
        await self.wait_launches(6)
        self.assertTrue(all(not self.procs[f"Bot{i}_Test"].alive for i in range(1, 6)))
        self.complete("Bot6_Test")
        await asyncio.wait_for(task, 2)

    async def test_failed_member_never_releases_next_wave(self):
        shared, task = self.start(6)
        await self.wait_launches(5)
        # A client can die without confirming the quest.  That is not a pass.
        self.procs["Bot1_Test"].alive = False
        self.procs["Bot1_Test"].returncode = 1
        await asyncio.wait_for(task, 2)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.launched()), 5)
        self.assertNotIn("Bot6_Test", self.launched())
        self.assertTrue(shared["batch_queue_settled"])

    async def test_exit_without_completion_is_not_a_pass(self):
        proc = WaveProc("Bot1_Test")
        entry = {"process": proc, "status": self.root / "missing.json", "entered": True}
        proc.alive = False
        proc.returncode = 0
        self.assertFalse(main.story_account_completed(entry))
        proc.status_snapshot["tutorial"] = "completed"
        self.assertTrue(main.story_account_completed(entry))

    async def test_count_input_accepts_thirty_but_not_thirty_one(self):
        context = SimpleNamespace(user_data={
            "step": "slava_count", "mode": "slava", "ip": "80.66.82.51", "port": 5125,
        })
        update = SimpleNamespace()
        with patch.object(main, "show_screen", new_callable=AsyncMock), \
                patch.object(main, "advance_after_port", new_callable=AsyncMock) as advance:
            await main.receive_slava(update, context, "30")
            self.assertEqual(context.user_data["count"], 30)
            advance.assert_awaited_once()
            context.user_data["step"] = "slava_count"
            context.user_data.pop("count", None)
            advance.reset_mock()
            await main.receive_slava(update, context, "31")
            advance.assert_not_awaited()
            self.assertNotIn("count", context.user_data)


if __name__ == "__main__":
    unittest.main()
