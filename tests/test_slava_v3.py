"""«Дядя Слава 3»: по пять ботов на каждом случайном сервере, без Telegram и игры."""
import json
import os
import random
import re
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import classic_main as main
import classic_rakbot as rakbot
from miniapp_http import PanelError
from slava_auto import (RANDOM_BOTS_PER_SERVER, RANDOM_SERVER_COUNT, RANDOM_TOTAL,
                        random_password, random_servers)


SERVERS = [(f"1.1.1.{i}", 7777) for i in range(1, 13)]


class RandomPoolTests(unittest.TestCase):
    def test_random_servers_sample_without_replacement(self):
        pool = random_servers(SERVERS, rng=random.Random(42))
        self.assertEqual(len(pool), RANDOM_SERVER_COUNT)
        self.assertEqual(len(set(pool)), RANDOM_SERVER_COUNT)
        self.assertTrue(set(pool) <= set(SERVERS))

    def test_random_servers_short_and_duplicated_input(self):
        short = SERVERS[:3]
        self.assertEqual(sorted(random_servers(short, rng=random.Random(1))), sorted(short))
        deduped = random_servers(SERVERS[:2] * 3, rng=random.Random(1))
        self.assertEqual(sorted(deduped), sorted(SERVERS[:2]))

    def test_random_password_is_six_digits(self):
        for _ in range(200):
            self.assertTrue(re.fullmatch(r"[0-9]{6}", random_password()))


class SlavaV3Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(rakbot, "DATA", Path(directory)))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "42"}, clear=True))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.enterContext(patch.object(main, "proxy_enabled", return_value=False))
        self.enterContext(patch.object(main, "LAUNCH_INTERVAL", 0))
        self.fetch = self.enterContext(patch.object(main, "fetch_servers", return_value=list(SERVERS)))
        self.real_launch = rakbot.launch
        self.launch = self.enterContext(patch.object(rakbot, "launch", side_effect=self.worker))
        self.shared = {}
        self.states = []

    def worker(self, ip, port, nick, mode, password, proxy, tutorial, *, quick):
        path = rakbot.profile_path(ip, port, nick).with_name("status.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        state = self.states.pop(0) if self.states else "submitted"
        path.write_text(json.dumps(dict(state=state)))
        proc = Mock(pid=0)
        proc.poll.return_value = None if state in ("submitted", "authenticated") else 1
        return proc, path

    async def launch_v3(self):
        await main.panel_action(self.shared, dict(action="start_slava_v3", batch=None))
        await self.shared["launch_task"]

    async def test_fifty_bots_five_per_server_nicks_and_passwords(self):
        self.assertEqual(main.mode_limit("slava_v3"), RANDOM_TOTAL)
        await self.launch_v3()
        calls = self.launch.call_args_list
        self.assertEqual(len(calls), RANDOM_TOTAL)
        self.fetch.assert_awaited_once()
        endpoints = [(c.args[0], c.args[1]) for c in calls]
        counts = Counter(endpoints)
        self.assertEqual(len(counts), RANDOM_SERVER_COUNT)
        self.assertEqual(set(counts.values()), {RANDOM_BOTS_PER_SERVER})
        self.assertTrue(set(endpoints) <= set(SERVERS))
        by_endpoint = {}
        for endpoint, call in zip(endpoints, calls):
            self.assertTrue(main.valid_nick(call.args[2]))
            by_endpoint.setdefault(endpoint, set()).add(call.args[2].casefold())
        self.assertTrue(all(len(nicks) == RANDOM_BOTS_PER_SERVER for nicks in by_endpoint.values()))
        passwords = [c.args[4] for c in calls]
        self.assertTrue(all(re.fullmatch(r"[0-9]{6}", password) for password in passwords))
        self.assertEqual(len(set(passwords)), RANDOM_TOTAL)
        for call in calls:
            self.assertEqual((call.args[3], call.args[5], call.args[6]), ("auto", None, True))
            self.assertTrue(call.kwargs["quick"])
        self.assertEqual(self.shared["batch_total"], RANDOM_TOTAL)
        self.assertEqual(len(self.shared["bots"]), RANDOM_TOTAL)
        self.assertTrue(all(entry["new_account"] and entry["story"] and entry["registering"]
                            for entry in self.shared["bots"].values()))
        for entry in self.shared["bots"].values():
            expected = f"account_{entry['nick']}_{entry['endpoint'].replace(':', '_')}.json"
            self.assertEqual(entry["account_file"], expected)
        state = main.panel_state(self.shared)
        self.assertEqual(state["total"], RANDOM_TOTAL)
        self.assertFalse(state["paired"])
        self.assertTrue(state["randomServers"] and state["multiServer"])
        for password in passwords:
            self.assertNotIn(password, json.dumps(state))
        self.assertIn("по 5 бота на 10 случайных серверах", main.batch_summary(self.shared))
        await main.stop_all(self.shared)

    async def test_taken_nick_retries_same_server_and_queue_switches_in_pool(self):
        # Бот №1: занят ник → ретрай на том же сервере. Бот №6 (первый на
        # втором сервере): очередь → ретрай на другом сервере пула.
        self.states = ["nickname_taken", "submitted"] + ["submitted"] * 4 + ["server_queue", "submitted"]
        await self.launch_v3()
        calls = self.launch.call_args_list
        self.assertEqual(len(calls), RANDOM_TOTAL + 2)
        self.assertEqual(calls[0].args[:2], calls[1].args[:2])
        self.assertNotEqual(calls[0].args[2].casefold(), calls[1].args[2].casefold())
        self.assertEqual(calls[0].args[4], calls[1].args[4])
        self.assertNotEqual(calls[6].args[:2], calls[7].args[:2])
        self.assertNotEqual(calls[6].args[2].casefold(), calls[7].args[2].casefold())
        self.assertEqual(calls[6].args[4], calls[7].args[4])
        self.assertIn(calls[7].args[:2], SERVERS)
        self.assertEqual(self.shared["bots"][1]["nick"], calls[1].args[2])
        self.assertEqual(self.shared["bots"][6]["endpoint"], f"{calls[7].args[0]}:{calls[7].args[1]}")
        self.assertEqual(len(self.shared["bots"]), RANDOM_TOTAL)
        await main.stop_all(self.shared)

    async def test_short_pool_five_bots_per_available_server(self):
        self.fetch.return_value = SERVERS[:3]
        await self.launch_v3()
        calls = self.launch.call_args_list
        self.assertEqual(len(calls), RANDOM_BOTS_PER_SERVER * 3)
        endpoints = [(c.args[0], c.args[1]) for c in calls]
        self.assertEqual(Counter(endpoints), {server: RANDOM_BOTS_PER_SERVER for server in SERVERS[:3]})
        passwords = [c.args[4] for c in calls]
        self.assertEqual(len(set(passwords)), RANDOM_BOTS_PER_SERVER * 3)
        self.assertTrue(all(re.fullmatch(r"[0-9]{6}", p) for p in passwords))
        self.assertEqual(main.panel_state(self.shared)["total"], RANDOM_BOTS_PER_SERVER * 3)
        await main.stop_all(self.shared)

    async def test_bot_max_below_total_rejects(self):
        os.environ["BOT_MAX"] = "20"
        self.assertEqual(main.mode_limit("slava_v3"), 20)
        with self.assertRaisesRegex(PanelError, "BOT_MAX=50"):
            await main.panel_action(self.shared, dict(action="start_slava_v3", batch=None))
        self.fetch.assert_awaited_once()
        self.launch.assert_not_called()
        self.assertNotIn("launch_task", self.shared)

    async def test_empty_server_list_rejects(self):
        self.fetch.return_value = []
        with self.assertRaisesRegex(PanelError, "Нет доступных серверов"):
            await main.panel_action(self.shared, dict(action="start_slava_v3", batch=None))
        self.launch.assert_not_called()
        self.assertNotIn("launch_task", self.shared)

    async def test_panel_rejects_client_supplied_targets(self):
        for field in ("nick", "password", "accounts", "endpoint", "count", "pairs"):
            with self.subTest(field=field), self.assertRaises(PanelError):
                await main.panel_action(self.shared,
                                        dict(action="start_slava_v3", batch=None, **{field: "x"}))
        self.fetch.assert_not_awaited()
        self.launch.assert_not_called()

    async def test_chat_button_launches_fifty(self):
        ctx = SimpleNamespace(user_data={}, bot_data=self.shared)
        chat = SimpleNamespace(type="private", send_message=AsyncMock(return_value=AsyncMock(text="start")))
        update = SimpleNamespace(effective_chat=chat, effective_user=SimpleNamespace(id=42))
        screen = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))

        async def click(button):
            update.callback_query = SimpleNamespace(data=button.callback_data, answer=AsyncMock())
            await main.button_callback(update, ctx)

        # «Дядя Слава 3» — отдельная кнопка главного меню, а не пункт «Дяди Славы 2».
        await click(next(b for row in main.menu().inline_keyboard for b in row if b.text == "Дядя Слава 2"))
        buttons = screen.call_args.kwargs["reply_markup"].inline_keyboard
        callbacks = [b.callback_data for row in buttons for b in row]
        self.assertEqual(callbacks, ["mode:slava_new", "mode:slava_pairs", "menu"])
        await click(next(b for row in main.menu().inline_keyboard for b in row if b.text == "Дядя Слава 3"))
        self.assertEqual(update.callback_query.data, "mode:slava_v3")
        await self.shared["launch_task"]
        self.assertEqual(self.launch.call_count, RANDOM_TOTAL)
        self.assertEqual(ctx.user_data, {})
        await main.stop_all(self.shared)

    async def test_account_receipt_uses_per_bot_filename(self):
        ip, port = SERVERS[0]
        path = rakbot.get_profile(ip, port, "Alex_Test", "042731")
        status = path.with_name("status.json")
        status.write_text('{"state":"authenticated","account_confirmed":true}')
        proc = Mock(pid=0)
        proc.poll.return_value = 1
        entry = dict(process=proc, status=status, nick="Alex_Test", endpoint=f"{ip}:{port}",
                     new_account=True, registering=True,
                     account_file=f"account_Alex_Test_{ip}_{port}.json")
        sent = {}

        async def send(**kwargs):
            sent.update(kwargs)

        await main.send_account_on_exit(entry, send)
        self.assertEqual(sent["document"].filename, f"account_Alex_Test_{ip}_{port}.json")
        self.assertEqual(json.loads(sent["document"].input_file_content)["password"], "042731")
        self.assertNotIn("042731", sent["caption"])
        self.assertEqual(entry["account_delivery"], "sent")

    def test_quick_launch_keeps_explicit_six_digit_password(self):
        used = set()
        nick = rakbot.random_nick(*SERVERS[0], used)
        used.add(nick.casefold())
        with patch.object(rakbot, "prepare_engine"), patch("subprocess.Popen") as popen:
            process, status = self.real_launch(*SERVERS[0], nick, "auto", "042731",
                                               tutorial=True, quick=True)
        pending = json.loads(status.with_name("pending.json").read_text())
        self.assertEqual(pending["password"], "042731")
        self.assertEqual(popen.call_args.args[0][-3:], ["auto", "tutorial", "quick"])
        self.assertNotIn("042731", str(popen.call_args.args[0]))
        for bad in ("12345", "1234567", "abcdef", "12345a", 123456):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bad_nick = rakbot.random_nick(*SERVERS[0], used)
                used.add(bad_nick.casefold())
                self.real_launch(*SERVERS[0], bad_nick, "auto", bad, tutorial=True, quick=True)


if __name__ == "__main__":
    unittest.main()
