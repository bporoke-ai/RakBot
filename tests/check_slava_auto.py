"""Offline checks for server choice and the Slava chat / Mini App launch paths."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
import classic_main as main
import classic_rakbot as rakbot
from miniapp_http import PanelError
from slava_auto import MAX_ATTEMPTS, RegistrationGate, available_servers, fetch_servers

FIRST = ("8.8.8.8", 5125)
SECOND = ("1.1.1.1", 7777)
ROW = dict(ip=FIRST[0], port="5125", online="500", maxonline="1500", status="")


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def test_select(self):
        rows = [None, {}, dict(ROW, ip=SECOND[0], port=7777, online=800), ROW, ROW]
        self.assertEqual(available_servers(rows), [FIRST, SECOND])

    def test_unavailable(self):
        for bad in (dict(online="1500"), dict(online=1501), dict(online=0), dict(online=True),
                    dict(maxonline=None), dict(queue="2"), dict(ip="127.0.0.1"), dict(port="99999"),
                    dict(status="maintenance"), dict(ip="224.0.0.1"), dict(port=5.1)):
            with self.subTest(bad=bad), self.assertRaises(PanelError):
                available_servers([dict(ROW, **bad)])

    async def test_fetch(self):
        async def chunks(size):
            yield b"["
            yield json.dumps(ROW).encode() + b"]"
        with patch.object(aiohttp, "ClientSession") as client:
            client.return_value.__aenter__.return_value = MagicMock()
            response = client.return_value.__aenter__.return_value.get.return_value.__aenter__.return_value
            response.status = 200
            response.content.iter_chunked = chunks
            self.assertEqual(await fetch_servers(), [FIRST])
            response.status = 503
            with self.assertRaises(PanelError):
                await fetch_servers()

    def test_no_switch_after_auth(self):
        gate = RegistrationGate()
        gate.observe("Please wait")
        gate.observe("Вход без очереди")
        self.assertTrue(gate.allow_auth({"o": 1, "r": 0}))
        gate.observe("Сервер заполнен")
        gate.reject("nickname_taken")
        self.assertIsNone(gate.rejection)

    def test_rejections_before_auth(self):
        gate = RegistrationGate()
        self.assertFalse(gate.allow_auth({"o": 1, "r": 1}))
        self.assertEqual(gate.rejection, "nickname_taken")
        gate = RegistrationGate()
        gate.observe("Вы в {ff0000}очереди. Позиция 42")
        self.assertFalse(gate.allow_auth({"o": 1, "r": 0}))
        self.assertEqual(gate.rejection, "server_queue")

    def test_only_explicit_registration_can_open_auth(self):
        for payload in (None, {}, {"t": 0}, {"o": 1}, {"o": 1, "r": False}, {"o": 1, "r": "0"},
                        {"o": True, "r": 0}, {"o": 1, "r": 2}):
            with self.subTest(payload=payload):
                gate = RegistrationGate()
                self.assertFalse(gate.allow_auth(payload))
                self.assertFalse(gate.started)
        gate = RegistrationGate()
        self.assertTrue(gate.allow_auth({"o": 1, "r": 0}))
        self.assertFalse(gate.allow_auth({"o": 1, "r": 1}))
        self.assertFalse(gate.allow_auth({"t": 0}))
        self.assertEqual(gate.rejection, "registration_conflict")

    def test_confirmation_requires_fresh_events(self):
        # События до начала регистрации не засчитываются.
        gate = RegistrationGate()
        gate.observe_game("spawn")
        gate.allow_auth({"o": 1, "r": 0})
        gate.submitted = True
        self.assertFalse(gate.confirmed)
        # Спавн/позиция могут прийти сразу после открытия регистрации, до
        # флага submitted: они записываются, но подтверждают только вместе с ним.
        for events in (["spawn"], ["spawn_menu"], ["quest", "position"]):
            gate = RegistrationGate()
            gate.allow_auth({"o": 1, "r": 0})
            for event in events:
                gate.observe_game(event)
            self.assertFalse(gate.confirmed)
            gate.submitted = True
            self.assertTrue(gate.confirmed)


class LaunchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(rakbot, "DATA", Path(directory)))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.fetch = self.enterContext(patch.object(main, "fetch_servers", return_value=[FIRST, SECOND]))
        self.real_launch = rakbot.launch
        self.launch = self.enterContext(patch.object(rakbot, "launch", side_effect=self.worker))
        self.shared = {}
        self.states = ["submitted"]
        self.request = dict(batch=None, action="start", mode="slava", quick=True, count=1)

    def worker(self, ip, port, nick, mode, password, proxy, tutorial, *, quick):
        path = rakbot.profile_path(ip, port, nick).with_name("status.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        state = self.states.pop(0)
        path.write_text(json.dumps(dict(state=state)))
        proc = Mock(pid=0, returncode=1)
        proc.poll.return_value = None if state == "submitted" else 1
        return proc, path

    async def panel(self):
        await main.panel_action(self.shared, self.request)
        await self.shared["launch_task"]

    async def test_queue_then_taken(self):
        self.states = ["server_queue", "nickname_taken", "submitted"]
        await self.panel()
        calls = self.launch.call_args_list
        self.assertEqual([c.args[:2] for c in calls], [FIRST, SECOND, SECOND])
        self.assertEqual(len({c.args[2] for c in calls}), 3)
        for call in calls:
            self.assertTrue(main.valid_nick(call.args[2]))
            self.assertEqual(call.args[3:], ("auto", None, None, True))
            self.assertTrue(call.kwargs["quick"])
        self.assertEqual(self.shared["endpoint"], "1.1.1.1:7777")
        self.assertEqual(self.shared["batch_total"], 1)
        self.assertEqual(self.shared["bots"][1]["nick"], calls[-1].args[2])

    async def test_only_server_has_a_queue(self):
        self.fetch.return_value = [FIRST]
        self.states = ["server_queue"]
        await self.panel()
        self.assertEqual(self.launch.call_count, 1)
        self.assertIn("без очереди", self.shared["batch_note"])

    async def test_limit(self):
        self.states = ["nickname_taken"] * (MAX_ATTEMPTS + 1)
        await self.panel()
        self.assertEqual(self.launch.call_count, MAX_ATTEMPTS)
        self.assertIn("Ник занят", self.shared["batch_note"])

    async def test_conflict_does_not_retry(self):
        self.request = dict(batch=None, action="start_slava_new")
        self.states = ["registration_conflict"]
        await self.panel()
        self.assertEqual(self.launch.call_count, 1)
        self.assertIn("Вход отменён", self.shared["batch_note"])

    async def test_no_retry_for_timeout_or_empty_list(self):
        self.fetch.side_effect = PanelError("Нет мест")
        with self.assertRaises(PanelError):
            await self.panel()
        self.launch.assert_not_called()
        self.fetch.side_effect = None
        self.states = ["timeout"]
        await self.panel()
        self.assertEqual(self.launch.call_count, 1)

    async def test_quick_rejects_mixed_inputs(self):
        for values in (dict(count=2), dict(mode="existing"), dict(endpoint="8.8.8.8:5125"),
                       dict(accounts=[dict(nick="Alex_Test")])):
            with self.assertRaises(PanelError):
                await main.panel_action(self.shared, dict(self.request, **values))
        self.fetch.assert_not_called()

    async def test_chat_and_manual(self):
        context = SimpleNamespace(user_data={}, bot_data=self.shared)
        message = SimpleNamespace(text="", edit_text=AsyncMock())
        update = SimpleNamespace(effective_chat=SimpleNamespace(send_message=AsyncMock(return_value=message)))
        with patch.object(main, "show_screen", new_callable=AsyncMock):
            await main.begin_mode(update, context, "slava_manual")
            self.assertEqual(context.user_data["step"], "ip")
            self.fetch.assert_not_called()
            await main.begin_mode(update, context, "slava")
            await self.shared["launch_task"]
        self.assertEqual(context.user_data, {})
        self.assertTrue(self.launch.call_args.kwargs["quick"])
        self.assertIn("Регистрация отправлена", self.shared["batch_note"])

    async def test_manual_registration_does_not_retry(self):
        self.states = ["nickname_taken"]
        self.request.update(quick=False, accounts=[dict(nick="Alex_Test", source="new")],
                            endpoint="8.8.8.8:5125")
        await self.panel()
        self.fetch.assert_not_called()
        self.assertFalse(self.launch.call_args.kwargs["quick"])
        self.assertEqual(self.launch.call_count, 1)

    def test_pending_password_private_until_confirmed(self):
        nick = rakbot.random_nick(*FIRST, set())
        with patch.object(rakbot, "prepare_engine"), patch("subprocess.Popen") as popen:
            process, status = self.real_launch(*FIRST, nick, "auto", tutorial=True, quick=True)
        pending = status.with_name("pending.json")
        password = json.loads(pending.read_text())["password"]
        self.assertTrue(password)
        self.assertEqual(popen.call_args.args[0][-3:], ["auto", "tutorial", "quick"])
        self.assertNotIn(password, str(popen.call_args.args[0]))
        process.poll.return_value = None
        entry = dict(process=process, status=status, nick=nick, story=True, registering=True,
                     endpoint="8.8.8.8:5125", proxy=False, tutorial_enabled=True)
        self.assertNotIn(password, main.format_private_status(1, entry))
        pending.replace(status.with_name("account.json"))
        status.write_text(json.dumps(dict(state="authenticated", account_confirmed=True)))
        self.assertIn(password, main.format_private_status(1, entry))
        self.assertNotIn(password, str(main.bot_card(1, entry, main.read_status(entry), None)))


if __name__ == "__main__":
    unittest.main()
