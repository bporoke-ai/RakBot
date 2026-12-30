"""Offline checks for SLAVA REG and its five-account wave barrier."""
import asyncio
import os
import pathlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import main  # noqa: E402
import rakbot  # noqa: E402

SERVER = ("80.66.82.19", 7030)
LIST = "Ivan_Petrov: first-pass\nOleg_Smirnov: second-pass"
SIX_LIST = LIST + ("\nPavel_Ivanov: third-pass\nDelta_Test: fourth-pass"
                   "\nEcho_Test: fifth-pass\nFoxtrot_Test: sixth-pass")


class FakeProc:
    """Alive for a few polls, then exits and records the exit in the shared log."""

    def __init__(self, nick, log, alive_polls=3):
        self.nick, self.log, self.left, self.exited = nick, log, alive_polls, False
        self.status_snapshot = None

    def poll(self):
        if self.exited:
            return 0
        if self.left > 0:
            self.left -= 1
            return None
        self.exited = True
        if self.status_snapshot is not None and getattr(self, "complete_on_exit", True):
            # This is an explicit full-chain confirmation, not merely process
            # exit or the intro reward.
            self.status_snapshot["story_chain"] = {"completed": True}
            self.status_snapshot["story_chain_completed"] = True
            self.status_snapshot["tutorial"] = "completed"
        self.log.append(("exit", self.nick))
        return 0


class SlavaRegTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(rakbot, "DATA", Path(tmp.name)))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "41"}, clear=True))
        self.send = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "proxy_enabled", return_value=False))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.enterContext(patch.object(main, "pick_proxy", return_value={"address": None, "label": "своё IP"}))
        self.enterContext(patch.object(main, "bot_launch_gap_sec", return_value=0))
        self.enterContext(patch.object(main, "SLAVA_REG_POLL_SEC", 0))
        self.ctx = SimpleNamespace(user_data={}, bot_data={}, args=[])
        self.progress = SimpleNamespace(text="start", edit_text=AsyncMock())
        self.chat = SimpleNamespace(type="private", send_message=AsyncMock(return_value=self.progress))
        msg = SimpleNamespace(text="", delete=AsyncMock())
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=41), effective_chat=self.chat,
                                      effective_message=msg, message=msg, callback_query=None)
        self.data = self.ctx.user_data
        self.log = []
        self.procs = {}
        self.alive_polls = 3
        self.complete_on_exit = True

    def fake_launch(self, ip, port, nick, mode, password, proxy, tutorial, **kwargs):
        self.log.append(("launch", nick, mode, password, tutorial))
        proc = FakeProc(nick, self.log, self.alive_polls)
        proc.complete_on_exit = self.complete_on_exit
        proc.status_snapshot = {"state": "authenticated", "in_world": True, "tutorial": "running"}
        self.procs[nick] = proc
        return proc, rakbot.DATA / f"{nick}.status.json"

    def read_state(self, entry):
        return "stopped" if entry["process"].exited else "authenticated"

    async def button(self, action):
        query = SimpleNamespace(data=action, answer=AsyncMock())
        self.update.callback_query = query
        await main.button_callback(self.update, self.ctx)
        self.update.callback_query = None

    async def write(self, *values):
        for value in values:
            self.update.message.text = value
            await main.receive_text(self.update, self.ctx)

    def all_sent_text(self):
        parts = [str(c.args[1]) for c in self.send.call_args_list if len(c.args) > 1]
        parts += [str(c.args[0]) for c in self.progress.edit_text.call_args_list if c.args]
        parts += [str(c.args[0]) for c in self.chat.send_message.call_args_list if c.args]
        return "\n".join(parts)

    async def run_flow(self, text):
        with (patch.object(rakbot, "launch", side_effect=self.fake_launch),
              patch.object(main, "read_state", side_effect=self.read_state)):
            await self.button("mode:slava_reg")
            await self.write("80.66.82.19:7030")
            await self.write(text)
            await self.ctx.bot_data["launch_task"]

    async def test_menu_offers_slava_reg(self):
        callbacks = [b.callback_data for row in main.menu().inline_keyboard for b in row]
        self.assertIn("mode:slava_reg", callbacks)

    def test_parse_accepts_colon_and_space_and_keeps_colons_in_password(self):
        pairs, error = main.parse_slava_reg_list(
            "Ivan_Petrov: first-pass\n\nOleg_Smirnov second:pass\nPavel_Ivanov:  a:b c  \n", None)
        self.assertIsNone(error)
        self.assertEqual(pairs, [("Ivan_Petrov", "first-pass"), ("Oleg_Smirnov", "second:pass"),
                                 ("Pavel_Ivanov", "a:b c")])

    def test_parse_rejects_with_messages_that_never_echo_a_password(self):
        cases = {
            "Ivan_Petrov: secret\nbadnick: secret-two": "Строка 2",
            "Ivan_Petrov:\n": "Строка 1",
            "Ivan_Petrov: s1\nIVAN_PETROV: s2": "Строка 2",
            "Ivan_Petrov: s1\nOleg_Smirnov: s2\nPavel_Ivanov: s3": "не больше 2",
            "  \n\n": "Список пуст",
        }
        for text, expected in cases.items():
            pairs, error = main.parse_slava_reg_list(text, 2)
            self.assertEqual(pairs, [], text)
            self.assertIn(expected, error)
            self.assertNotIn("secret", error)
            self.assertNotIn("s1", error)

    async def test_list_is_deleted_and_launch_is_wave(self):
        await self.run_flow(LIST)
        self.assertEqual(self.update.message.delete.await_count, 1)  # only the list message
        launches = [item for item in self.log if item[0] == "launch"]
        self.assertEqual([(n, m, p, t) for _, n, m, p, t in launches],
                         [("Ivan_Petrov", "existing", "first-pass", True),
                          ("Oleg_Smirnov", "existing", "second-pass", True)])
        # Both members of the first wave are launched before either exit.
        order = [item[:2] for item in self.log]
        self.assertEqual(order[:2], [("launch", "Ivan_Petrov"), ("launch", "Oleg_Smirnov")])
        self.assertEqual(set(order[2:]), {("exit", "Ivan_Petrov"), ("exit", "Oleg_Smirnov")})
        self.assertEqual(self.ctx.bot_data["batch_total"], 2)
        self.assertNotIn("first-pass", self.all_sent_text())
        self.assertNotIn("second-pass", self.all_sent_text())

    async def test_exit_without_confirmed_story_stops_queue(self):
        self.complete_on_exit = False
        await self.run_flow(SIX_LIST)
        launched = [item[1] for item in self.log if item[0] == "launch"]
        self.assertEqual(launched, ["Ivan_Petrov", "Oleg_Smirnov", "Pavel_Ivanov", "Delta_Test", "Echo_Test"])
        self.assertNotIn("Foxtrot_Test", self.procs)
        self.assertTrue(self.ctx.bot_data["batch_queue_settled"])

    async def test_stuck_account_stops_queue_without_starting_next(self):
        async def stop(entry):
            entry["process"].left = 0  # the terminated client exits on the next check

        self.alive_polls = 10 ** 6
        self.complete_on_exit = False
        with (patch.object(main, "SLAVA_REG_ACCOUNT_TIMEOUT_SEC", 0),
              patch.object(main, "stop_process", new_callable=AsyncMock, side_effect=stop) as stop_mock):
            await self.run_flow(SIX_LIST)
        stopped = {c.args[0]["nick"] for c in stop_mock.await_args_list}
        self.assertTrue(stopped)
        self.assertTrue(stopped <= {"Ivan_Petrov", "Oleg_Smirnov", "Pavel_Ivanov", "Delta_Test", "Echo_Test"})
        launched = [item[1] for item in self.log if item[0] == "launch"]
        self.assertEqual(launched, ["Ivan_Petrov", "Oleg_Smirnov", "Pavel_Ivanov", "Delta_Test", "Echo_Test"])
        self.assertNotIn("Foxtrot_Test", self.procs)
        self.assertTrue(self.ctx.bot_data["batch_queue_settled"])

    async def test_invalid_list_never_launches_and_message_is_removed(self):
        with patch.object(rakbot, "launch", side_effect=self.fake_launch) as launch:
            await self.button("mode:slava_reg")
            await self.write("80.66.82.19:7030")
            await self.write("Ivan_Petrov secret-one\nBad-Nick: secret-two")
            self.assertEqual(self.data["step"], "slava_reg_list")
            self.assertNotIn("launch_task", self.ctx.bot_data)
            launch.assert_not_called()
        self.assertEqual(self.update.message.delete.await_count, 1)
        self.assertIn("Строка 2", str(self.chat.send_message.call_args))
        self.assertNotIn("secret", str(self.chat.send_message.call_args))

    async def test_endpoint_needs_public_ip_and_port(self):
        await self.button("mode:slava_reg")
        for bad in ("80.66.82.19", "80.66.82.19:70000", "80.66.82.19:abc", "10.0.0.5:7030", "not-an-ip:7030"):
            await self.write(bad)
            self.assertEqual(self.data["step"], "slava_reg_endpoint", bad)

    async def test_bot_max_limits_the_list(self):
        with patch.dict(os.environ, {"BOT_MAX": "2"}):
            await self.button("mode:slava_reg")
            await self.write("80.66.82.19:7030")
            await self.write("A_One: p1\nA_Two: p2\nA_Three: p3")
            self.assertEqual(self.data["step"], "slava_reg_list")
            self.assertNotIn("launch_task", self.ctx.bot_data)

    @staticmethod
    def reg_names(count):
        return [f"Test_Name{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(count)]

    def test_thirty_nick_cap_in_parties_of_five(self):
        # One SLAVA REG run takes up to 30 nicks, launched in parties of 5
        # (30 nicks = 6 parties); a smaller BOT_MAX still narrows the cap.
        self.assertEqual(main.SLAVA_REG_MAX_ACCOUNTS, 30)
        self.assertEqual(main.SLAVA_REG_WAVE_SIZE, 5)
        self.assertEqual(main.STORY_WAVE_SIZE, 5)
        self.assertEqual(main.slava_reg_limit(), 30)
        with patch.dict(os.environ, {"BOT_MAX": "2"}):
            self.assertEqual(main.slava_reg_limit(), 2)
        with patch.dict(os.environ, {"BOT_MAX": "999"}):
            self.assertEqual(main.slava_reg_limit(), 30)

        thirty = "\n".join(f"{nick}: pass{i}" for i, nick in enumerate(self.reg_names(30)))
        pairs, error = main.parse_slava_reg_list(thirty, main.slava_reg_limit())
        self.assertIsNone(error)
        self.assertEqual(len(pairs), 30)

        thirty_one = thirty + f"\n{self.reg_names(31)[30]}: pass30"
        pairs, error = main.parse_slava_reg_list(thirty_one, main.slava_reg_limit())
        self.assertEqual(pairs, [])
        self.assertIn("не больше 30", error)

    async def test_thirty_nicks_launch_in_six_parties_of_five(self):
        names = self.reg_names(30)
        text = "\n".join(f"{nick}: pass{i}" for i, nick in enumerate(names))
        await self.run_flow(text)
        launched = [item[1] for item in self.log if item[0] == "launch"]
        self.assertEqual(launched, names)
        self.assertEqual(self.ctx.bot_data["batch_total"], 30)
        self.assertTrue(self.ctx.bot_data["batch_queue_settled"])
        # The first party is five members launched before any of them exits.
        order = [item[:2] for item in self.log]
        self.assertEqual(order[:5], [("launch", nick) for nick in names[:5]])
        self.assertNotIn(("exit", names[0]), order[:5])

    async def test_thirty_one_nicks_never_launch(self):
        text = "\n".join(f"{nick}: pass{i}" for i, nick in enumerate(self.reg_names(31)))
        with patch.object(rakbot, "launch", side_effect=self.fake_launch) as launch:
            await self.button("mode:slava_reg")
            await self.write("80.66.82.19:7030")
            await self.write(text)
            self.assertEqual(self.data["step"], "slava_reg_list")
            self.assertNotIn("launch_task", self.ctx.bot_data)
            launch.assert_not_called()
        self.assertIn("не больше 30", str(self.chat.send_message.call_args))

    def test_no_random_generation_in_slava_reg(self):
        source = Path(main.__file__).read_text(encoding="utf-8")
        block = source.split("async def receive_slava_reg", 1)[1].split("def parse_server_endpoint", 1)[0]
        self.assertNotIn("random_story_nick", block)
        self.assertNotIn("random_nick", block)


if __name__ == "__main__":
    unittest.main()
