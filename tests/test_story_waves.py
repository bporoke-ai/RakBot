"""Offline regressions for the SLAVA REG rolling five-account window."""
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
        self.chat = SimpleNamespace(type="private")
        self.reply_document = AsyncMock()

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
        self.enterContext(patch.object(main, "pick_proxy", return_value={
            "address": None, "label": "напрямую", "used": 0, "index": 0,
        }))
        self.enterContext(patch.object(main, "CBT2_WAVE_STAGGER_SEC", 0))
        self.enterContext(patch.object(main, "SLAVA_REG_POLL_SEC", 0.005))
        self.enterContext(patch.object(main, "SLAVA_REG_ACCOUNT_TIMEOUT_SEC", 2))
        self.launches = []
        self.events = []
        self.procs = {}
        self.lock = threading.Lock()
        self.progress = Progress()

        def launch(ip, port, nick, mode, password, proxy, tutorial, **kwargs):
            proc = WaveProc(nick)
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
            entry["process"].returncode = -15
            entry["process"].state_snapshot = {"state": "stopped"}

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

    def start(self, count=6):
        accounts = [(f"Bot{i}_Test", f"pass{i}") for i in range(1, count + 1)]
        shared = {"bots": {}, "stop_launch": False, "batch_total": count, "batch_attempted": 0}
        task = asyncio.create_task(
            main.run_batch(shared, accounts, "80.66.82.51", 5125, "existing", self.progress, True)
        )
        return shared, task

    def complete(self, nick, kind="chain"):
        proc = self.procs[nick]
        if kind == "intro":
            # The SLAVA REG worker's terminal signal: verified 20 000 reward,
            # published as a completed story_chain before it disconnects.
            proc.status_snapshot["tutorial"] = "completed"
            proc.status_snapshot["story_initial_reward"] = {"amount": 20000}
            proc.status_snapshot["story_reward"] = {"amount": 20000}
            proc.status_snapshot["story_chain"] = {"completed": True, "step": "intro_reward"}
            proc.status_snapshot["story_chain_completed"] = True
            proc.status_snapshot["story_completed"] = True
        elif kind == "chain":
            proc.status_snapshot["story_chain"] = {"completed": True, "completed_at": 123.0}
            proc.status_snapshot["story_chain_completed"] = True
            proc.status_snapshot["tutorial"] = "completed"
        else:
            raise ValueError(kind)

    def finish(self, nick, returncode=0):
        proc = self.procs[nick]
        proc.alive = False
        proc.returncode = returncode
        proc.state_snapshot = {"state": "stopped"}

    async def test_next_account_replaces_finished_member_after_intro_reward_and_clean_exit(self):
        shared, task = self.start(6)
        await self.wait_until(lambda: len(self.launched()) == 5)
        await asyncio.sleep(0.05)
        self.assertEqual(self.launched(), [f"Bot{i}_Test" for i in range(1, 6)])

        # The verified 20 000 reward alone is not enough while the client is
        # still connected: the slot is freed only by the clean exit.
        self.complete("Bot1_Test", kind="intro")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.launched()), 5)
        self.assertTrue(self.procs["Bot1_Test"].alive)

        # Bot1 disconnects after the reward: Bot6 immediately takes its slot
        # even though Bot2..Bot5 are still in game (rolling window, no barrier).
        self.finish("Bot1_Test")
        await self.wait_until(lambda: len(self.launched()) == 6)
        self.assertEqual(self.launched()[5], "Bot6_Test")
        self.assertTrue(all(self.procs[f"Bot{i}_Test"].alive for i in range(2, 6)))

        self.complete("Bot6_Test", kind="intro")
        self.finish("Bot6_Test")
        for i in range(2, 6):
            self.complete(f"Bot{i}_Test", kind="intro")
            self.finish(f"Bot{i}_Test")
        result = await asyncio.wait_for(task, 2)
        self.assertTrue(result)

        self.assertEqual(shared["batch_total"], 6)
        self.assertTrue(shared["batch_queue_settled"])
        documents = [call.kwargs for call in self.progress.reply_document.await_args_list]
        self.assertEqual(len(documents), 6)
        self.assertEqual([item["filename"] for item in documents], ["account.json"] * 6)
        self.assertTrue(all(item["protect_content"] for item in documents))
        payloads = [json.load(item["document"]) for item in documents]
        self.assertEqual(
            {payload["nick"] for payload in payloads},
            {f"Bot{i}_Test" for i in range(1, 7)},
        )
        for payload in payloads:
            self.assertEqual(
                set(payload),
                {"ip", "ip_port", "port", "nick", "password", "story_completed"},
            )
            self.assertEqual(payload["ip"], "80.66.82.51")
            self.assertEqual(payload["ip_port"], "80.66.82.51:5125")
            self.assertEqual(payload["port"], 5125)
            self.assertTrue(payload["story_completed"])
            number = int(payload["nick"].removeprefix("Bot").split("_")[0])
            self.assertEqual(payload["password"], f"pass{number}")

    async def test_failed_member_never_releases_next_account(self):
        shared, task = self.start(6)
        await self.wait_until(lambda: len(self.launched()) == 5)
        self.finish("Bot1_Test", returncode=1)
        result = await asyncio.wait_for(task, 2)
        self.assertFalse(result)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.launched()), 5)
        self.assertNotIn("Bot6_Test", self.launched())
        self.assertTrue(shared["batch_queue_settled"])
        self.assertTrue(all(not self.procs[f"Bot{i}_Test"].alive for i in range(1, 6)))

    async def test_clean_exit_without_story_never_releases_next_account(self):
        shared, task = self.start(6)
        await self.wait_until(lambda: len(self.launched()) == 5)
        for i in range(1, 6):
            self.finish(f"Bot{i}_Test")
        result = await asyncio.wait_for(task, 2)
        self.assertFalse(result)
        self.assertEqual(len(self.launched()), 5)
        self.assertNotIn("Bot6_Test", self.launched())
        self.assertTrue(shared["batch_queue_settled"])


if __name__ == "__main__":
    unittest.main()
