"""Offline checks for HACKING: nick parsing, Telegram dialog and five-nick waves."""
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
import hacking  # noqa: E402
import main  # noqa: E402
import rakbot  # noqa: E402


class FakeProc:
    def __init__(self):
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None


class HackingParserTests(unittest.TestCase):
    def test_multiline_numbered_and_comma_lists(self):
        text = "1. Nick_Name\n2) Ivan_Petrov\n- Player_123\nOleg_Smirnov, Test_User; nick_name"
        nicks, error = hacking.parse_hacking_nicks(text)
        self.assertIsNone(error)
        self.assertEqual(nicks, ["Nick_Name", "Ivan_Petrov", "Player_123",
                                 "Oleg_Smirnov", "Test_User"])

    def test_up_to_fifty_nicks(self):
        nicks = [f"User_{i}" for i in range(50)]
        parsed, error = hacking.parse_hacking_nicks("\n".join(nicks))
        self.assertIsNone(error)
        self.assertEqual(parsed, nicks)
        _, error = hacking.parse_hacking_nicks("\n".join(nicks + ["Extra_One"]))
        self.assertIn("не больше 50", error)

    def test_invalid_and_empty_nicks(self):
        for bad in ("", "   ", "12345", "_Ivan", "Ivan_", "Ivan Petrov!", "A", "X" * 40):
            nicks, error = hacking.parse_hacking_nicks(bad)
            self.assertEqual(nicks, [])
            self.assertIsNotNone(error, bad)
            self.assertNotIn("пароль", error.lower())

    def test_password_order_and_messages(self):
        self.assertEqual(hacking.HACKING_PASSWORDS, ("123123", "123456", "qwerty"))
        self.assertEqual(hacking.HACKING_WAVE_SIZE, 5)
        self.assertEqual(hacking.HACKING_MAX_NICKS, 50)
        msg = hacking.format_success_message("Ivan_Petrov", "qwerty", "1.2.3.4", 7030)
        self.assertIn("Ivan_Petrov", msg)
        self.assertIn("в игре", msg)
        self.assertIn("qwerty", msg)


class HackingFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(rakbot, "DATA", Path(tmp.name)))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "41"}, clear=True))
        self.show = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "proxy_enabled", return_value=False))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.enterContext(patch.object(main, "bot_launch_gap_sec", return_value=0))
        self.launch = self.enterContext(patch.object(main, "launch_hacking", new_callable=AsyncMock))
        self.ctx = SimpleNamespace(user_data={}, bot_data={}, args=[])
        self.progress = SimpleNamespace(text="start", edit_text=AsyncMock())
        self.chat = SimpleNamespace(type="private", send_message=AsyncMock(return_value=self.progress))
        msg = SimpleNamespace(text="", delete=AsyncMock())
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=41), effective_chat=self.chat,
                                      effective_message=msg, message=msg, callback_query=None)
        self.data = self.ctx.user_data

    async def button(self, action):
        query = SimpleNamespace(data=action, answer=AsyncMock())
        self.update.callback_query = query
        await main.button_callback(self.update, self.ctx)
        self.update.callback_query = None

    async def write(self, value):
        self.update.message.text = value
        await main.receive_text(self.update, self.ctx)

    async def test_menu_has_hacking_and_flow_accepts_ip_port_then_list(self):
        markup = main.menu()
        labels = [btn.text for row in markup.inline_keyboard for btn in row]
        self.assertTrue(any("HACKING" in label for label in labels))

        await self.button("mode:hacking")
        self.assertEqual(self.data["step"], "hacking_endpoint")
        self.assertIn("IP:порт", self.show.call_args.args[1])

        await self.write("not-an-ip:7030")
        self.assertEqual(self.data["step"], "hacking_endpoint")
        await self.write("80.66.82.19")
        self.assertEqual(self.data["step"], "hacking_endpoint")
        await self.write("80.66.82.19:7030")
        self.assertEqual(self.data["step"], "hacking_nicks")
        self.assertEqual((self.data["ip"], self.data["port"]), ("80.66.82.19", 7030))
        self.assertIn("123123", self.show.call_args.args[1])

        await self.write("Ivan_Petrov\nOleg_Smirnov\nNick_Name")
        self.launch.assert_awaited_once()
        self.assertEqual(self.launch.call_args.args[2], ["Ivan_Petrov", "Oleg_Smirnov", "Nick_Name"])

    async def test_one_by_one_nicks_and_start_button(self):
        await self.button("mode:hacking")
        await self.write("80.66.82.19:7030")
        await self.write("Ivan_Petrov")
        self.assertEqual(self.data["nicks"], ["Ivan_Petrov"])
        self.launch.assert_not_awaited()
        labels = [btn.text for row in self.show.call_args.kwargs["reply_markup"].inline_keyboard for btn in row]
        self.assertIn("▶ Запустить", labels)
        await self.write("ivan_petrov")  # duplicate, case-insensitive
        self.assertEqual(self.data["nicks"], ["Ivan_Petrov"])
        await self.write("Oleg_Smirnov")
        self.assertEqual(self.data["nicks"], ["Ivan_Petrov", "Oleg_Smirnov"])
        await self.button("hacking:start")
        self.launch.assert_awaited_once()
        self.assertEqual(self.launch.call_args.args[2], ["Ivan_Petrov", "Oleg_Smirnov"])

    async def test_bad_nick_list_is_rejected_without_launch(self):
        await self.button("mode:hacking")
        await self.write("80.66.82.19:7030")
        await self.write("Ivan_Petrov\n!!bad!!")
        self.launch.assert_not_awaited()
        self.assertEqual(self.data["step"], "hacking_nicks")
        self.assertIn("не похож на ник", self.show.call_args.args[1])


class HackingRunnerTests(unittest.IsolatedAsyncioTestCase):
    def make_env(self, states_by_key, *, active_log=None):
        """states_by_key[(nick, password)] is a sequence of states per poll."""
        active_log = active_log if active_log is not None else []
        log = []
        current = {"count": 0, "max": 0}

        def launch(ip, port, nick, mode, password, proxy):
            self.assertEqual(mode, "existing")
            log.append(("launch", nick, password))
            current["count"] += 1
            current["max"] = max(current["max"], current["count"])
            active_log.append((nick, password))
            return FakeProc(), Path(f"/tmp/{nick}.status.json")

        def read_state_info(entry):
            key = (entry["nick"], entry["password"])
            seq = states_by_key.get(key, ("auth_password_rejected",))
            idx = entry.setdefault("_polls", 0)
            entry["_polls"] = idx + 1
            state = seq[min(idx, len(seq) - 1)]
            if state == "in_world":
                return {"state": "submitted", "in_world": True}
            return {"state": state, "in_world": False}

        async def stop_process(entry):
            log.append(("stop", entry["nick"], entry["password"]))
            entry["process"].stopped = True
            if (entry["nick"], entry["password"]) in active_log:
                active_log.remove((entry["nick"], entry["password"]))
            current["count"] -= 1

        shared = {"bots": {}, "batch_attempted": 0, "batch_pending_count": 0,
                  "batch_queue_settled": False, "stop_launch": False}
        chat = SimpleNamespace(send_message=AsyncMock())
        publish = AsyncMock()
        return shared, chat, publish, log, launch, read_state_info, stop_process, current

    async def test_password_order_and_success_report(self):
        states = {
            ("Ivan_Petrov", "123123"): ("auth_password_rejected",),
            ("Ivan_Petrov", "123456"): ("logging_in", "authenticated"),
        }
        shared, chat, publish, log, launch, read_state_info, stop, _ = self.make_env(states)
        found = await hacking.run_hacking(
            shared=shared, chat=chat, nicks=["Ivan_Petrov"], ip="1.2.3.4", port=7030,
            publish=publish, launch=launch, read_state_info=read_state_info, stop_process=stop,
            poll_sec=0.001,
        )
        self.assertEqual(found, [("Ivan_Petrov", "123456")])
        self.assertEqual([item[2] for item in log if item[0] == "launch"],
                         ["123123", "123456"])
        self.assertEqual(len(log), 4)  # 2 launches + 2 stops
        msgs = [call.args[0] for call in chat.send_message.call_args_list]
        self.assertTrue(any("Ivan_Petrov" in m and "в игре" in m and "123456" in m for m in msgs))
        self.assertTrue(any("В игре: 1" in m for m in msgs))
        self.assertEqual(shared["bots"], {})

    async def test_all_passwords_failed_reports_zero(self):
        shared, chat, publish, log, launch, read_state_info, stop, _ = self.make_env({})
        found = await hacking.run_hacking(
            shared=shared, chat=chat, nicks=["Ivan_Petrov"], ip="1.2.3.4", port=7030,
            publish=publish, launch=launch, read_state_info=read_state_info, stop_process=stop,
            poll_sec=0.001,
        )
        self.assertEqual(found, [])
        self.assertEqual([item[2] for item in log if item[0] == "launch"],
                         list(hacking.HACKING_PASSWORDS))
        msgs = [call.args[0] for call in chat.send_message.call_args_list]
        self.assertEqual(len(msgs), 1)
        self.assertIn("В игре: 0", msgs[0])
        self.assertNotIn("в игре!", msgs[0])

    async def test_waves_of_five_barrier_and_concurrency(self):
        nicks = [f"Nick_{i}" for i in range(12)]
        states = {(nick, "123123"): ("logging_in", "authenticated") for nick in nicks}
        shared, chat, publish, log, launch, read_state_info, stop, current = self.make_env(states)
        found = await hacking.run_hacking(
            shared=shared, chat=chat, nicks=nicks, ip="1.2.3.4", port=7030,
            publish=publish, launch=launch, read_state_info=read_state_info, stop_process=stop,
            poll_sec=0.001,
        )
        self.assertEqual(len(found), 12)
        self.assertEqual(current["max"], 5)
        # First five are launched before any of them is stopped; the 6th nick
        # must not start until all five of the first wave are done.
        first_launches = [item[1] for item in log if item[0] == "launch"][:5]
        self.assertEqual(first_launches, nicks[:5])
        first_stops = [item[1] for item in log if item[0] == "stop"][:5]
        self.assertEqual(set(first_stops), set(nicks[:5]))
        sixth_launch = next(i for i, item in enumerate(log)
                            if item[0] == "launch" and item[1] == nicks[5])
        fifth_stop = max(i for i, item in enumerate(log)
                         if item[0] == "stop" and item[1] in nicks[:5])
        self.assertGreater(sixth_launch, fifth_stop)
        self.assertEqual(shared["batch_pending_count"], 0)
        self.assertTrue(shared["batch_queue_settled"])

    async def test_transient_submitted_before_rejection_is_not_success(self):
        states = {
            ("Ivan_Petrov", "123123"): ("submitted", "auth_password_rejected"),
            ("Ivan_Petrov", "123456"): ("in_world",),
        }
        shared, chat, publish, log, launch, read_state_info, stop, _ = self.make_env(states)
        found = await hacking.run_hacking(
            shared=shared, chat=chat, nicks=["Ivan_Petrov"], ip="1.2.3.4", port=7030,
            publish=publish, launch=launch, read_state_info=read_state_info,
            stop_process=stop, poll_sec=0.001, submitted_confirm_sec=0.05,
        )
        self.assertEqual(found, [("Ivan_Petrov", "123456")])
        msgs = [call.args[0] for call in chat.send_message.call_args_list]
        self.assertEqual(len([m for m in msgs if "в игре!" in m]), 1)
        self.assertIn("123456", msgs[0])

    async def test_stable_submitted_without_in_world_is_confirmed(self):
        states = {("Ivan_Petrov", "123123"): ("submitted",) * 100}
        shared, chat, publish, log, launch, read_state_info, stop, _ = self.make_env(states)
        found = await hacking.run_hacking(
            shared=shared, chat=chat, nicks=["Ivan_Petrov"], ip="1.2.3.4", port=7030,
            publish=publish, launch=launch, read_state_info=read_state_info,
            stop_process=stop, poll_sec=0.001, submitted_confirm_sec=0.005,
        )
        self.assertEqual(found, [("Ivan_Petrov", "123123")])

    async def test_stop_request_aborts_cleanly(self):
        nicks = [f"Nick_{i}" for i in range(6)]
        states = {(nick, pw): ("logging_in",) * 100
                  for nick in nicks for pw in hacking.HACKING_PASSWORDS}
        shared, chat, publish, log, launch, read_state_info, stop, current = self.make_env(states)

        async def stop_soon(header, *, force=True):
            shared["stop_launch"] = True

        found = await hacking.run_hacking(
            shared=shared, chat=chat, nicks=nicks, ip="1.2.3.4", port=7030,
            publish=stop_soon, launch=launch, read_state_info=read_state_info, stop_process=stop,
            poll_sec=0.001,
        )
        self.assertEqual(found, [])
        self.assertEqual(current["count"], 0)
        self.assertEqual(shared["bots"], {})
        msgs = [call.args[0] for call in chat.send_message.call_args_list]
        self.assertTrue(any("остановлен" in m for m in msgs))


class HackingLaunchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(rakbot, "DATA", Path(tmp.name)))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "41"}, clear=True))
        self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "proxy_enabled", return_value=False))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.run_hacking = self.enterContext(
            patch.object(main, "run_hacking", new_callable=AsyncMock, return_value=[])
        )
        self.ctx = SimpleNamespace(user_data={}, bot_data={}, args=[])
        self.progress = SimpleNamespace(text="start", edit_text=AsyncMock())
        self.chat = SimpleNamespace(type="private", send_message=AsyncMock(return_value=self.progress))
        msg = SimpleNamespace(text="", delete=AsyncMock())
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=41), effective_chat=self.chat,
                                      effective_message=msg, message=msg, callback_query=None)
        self.ctx.user_data.update(mode="hacking", ip="1.2.3.4", port=7030)

    async def test_launch_hacking_wires_shared_state_and_task(self):
        nicks = [f"Nick_{i}" for i in range(7)]
        await main.launch_hacking(self.update, self.ctx, nicks)
        task = self.ctx.bot_data["launch_task"]
        self.assertTrue(await self._finish(task))
        self.run_hacking.assert_awaited_once()
        kwargs = self.run_hacking.call_args.kwargs
        self.assertEqual(kwargs["nicks"], nicks)
        self.assertEqual((kwargs["ip"], kwargs["port"]), ("1.2.3.4", 7030))
        self.assertEqual(kwargs["chat"], self.chat)
        self.assertEqual(self.ctx.bot_data["batch_total"], 7)
        self.assertEqual(self.ctx.bot_data["batch_pending_count"], 7)
        self.assertFalse(self.ctx.bot_data["stop_launch"])

    async def test_launch_hacking_refuses_while_other_run_active(self):
        self.ctx.bot_data["launch_task"] = asyncio.get_running_loop().create_task(asyncio.sleep(10))
        try:
            await main.launch_hacking(self.update, self.ctx, ["Nick_1"])
            self.run_hacking.assert_not_awaited()
            self.assertIn("остановите", main.show_screen.call_args.args[1])
        finally:
            task = self.ctx.bot_data["launch_task"]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _finish(self, task):
        await asyncio.gather(task)
        return True


if __name__ == "__main__":
    unittest.main()
