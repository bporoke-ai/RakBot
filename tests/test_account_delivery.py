"""Use the real profile writer, a fake game process and an offline Telegram sender."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import classic_main as main
import classic_rakbot as rakbot
from telegram.error import TelegramError


class AccountDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(rakbot, "DATA", Path(root)))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "42"}, clear=True))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.enterContext(patch.object(main, "fetch_servers", return_value=[("1.1.1.1", 7777)]))
        self.enterContext(patch.object(rakbot, "prepare_engine"))
        self.enterContext(patch.object(rakbot.subprocess, "Popen", side_effect=self.process))
        self.shared = {}
        self.app = SimpleNamespace(bot_data=self.shared, bot=AsyncMock())
        self.send = self.app.bot.send_document
        await main.init_panel(self.app)
        self.request = dict(action="start", batch=None, mode="slava", quick=True, count=1)
        self.rejected = False

    def process(self, args, **kwargs):
        profile = Path(args[2])
        proc = Mock(pid=0)
        proc.poll.return_value = None
        proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
        status = profile.with_name("status.json")
        if self.rejected:
            status.write_text('{"state":"nickname_taken"}')
            proc.poll.return_value = 1
            self.rejected = False
        else:
            status.write_text('{"state":"submitted","account_confirmed":false}')
        return proc

    async def launch(self, **changes):
        await main.panel_action(self.shared, dict(self.request, **changes))
        await self.shared["launch_task"]
        return self.shared["bots"][1]

    def confirm(self, entry):
        pending = entry["status"].with_name("pending.json")
        account = json.loads(pending.read_text())
        pending.replace(pending.with_name("account.json"))
        entry["status"].write_text('{"state":"authenticated","account_confirmed":true}')
        return account

    async def test_natural_exit_final_nickname_and_owner_only(self):
        self.rejected = True
        entry = await self.launch(chat_id=-100)
        account = self.confirm(entry)
        self.assertTrue(main.valid_nick(account["nick"]))
        self.assertEqual(account["nick"], entry["nick"])
        self.assertTrue(account["password"])
        self.assertNotIn(account["password"], json.dumps(main.panel_state(self.shared)))
        path = entry["status"].with_name("account.json")
        path.write_text(json.dumps(dict(account, private_note="not for export")))
        await asyncio.sleep(0)
        self.send.assert_not_awaited()
        entry["status"].write_text('{"state":"disconnected","account_confirmed":true}')
        entry["process"].poll.return_value = 1
        await asyncio.wait_for(self.shared["account_delivery_task"], timeout=2)
        await main.stop_all(self.shared)
        await main.shutdown(self.app)
        self.send.assert_awaited_once()
        sent = self.send.await_args.kwargs
        self.assertEqual(sent["chat_id"], 42)
        self.assertEqual(sent["document"].filename, "account.json")
        self.assertEqual(json.loads(sent["document"].input_file_content), account)
        self.assertEqual(set(account), {"nick", "ip", "port", "password"})
        self.assertNotIn(account["password"], sent["caption"])
        self.assertEqual(entry["account_delivery"], "sent")

    async def test_manual_single_registration_and_individual_stop(self):
        entry = await self.launch(quick=False, endpoint="1.1.1.1:7777",
                                  accounts=[dict(nick="Alex_Test", source="new")])
        self.confirm(entry)
        await main.stop_one(self.shared, 1)
        await main.stop_one(self.shared, 1)
        self.send.assert_awaited_once()

    async def test_v2_chat_creates_one_fresh_account_and_sends_only_after_exit(self):
        ctx = SimpleNamespace(user_data={}, bot_data=self.shared)
        chat = SimpleNamespace(type="private", send_message=AsyncMock(return_value=AsyncMock(text="start")))
        update = SimpleNamespace(effective_chat=chat, effective_user=SimpleNamespace(id=42))
        screen = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))
        self.rejected = True
        saved = rakbot.get_profile("1.1.1.1", 7777, "Existing_Test", "previous")
        before = saved.read_bytes()

        async def click(button):
            update.callback_query = SimpleNamespace(data=button.callback_data, answer=AsyncMock())
            await main.button_callback(update, ctx)

        await click(next(b for row in main.menu().inline_keyboard for b in row if b.text == "Дядя Слава 2"))
        buttons = screen.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertNotIn("launch_task", self.shared)
        await click(next(b for row in buttons for b in row if "Новый аккаунт" in b.text))
        await self.shared["launch_task"]
        self.assertEqual(self.shared["batch_total"], 1)
        entry = self.shared["bots"][1]
        self.assertTrue(entry["story"] and entry["new_account"] and entry["registering"])
        self.assertNotEqual(entry["nick"], "Existing_Test")
        self.assertEqual(saved.read_bytes(), before)
        self.send.assert_not_awaited()
        account = self.confirm(entry)
        await main.stop_all(self.shared)
        self.send.assert_awaited_once()
        self.assertEqual(json.loads(self.send.await_args.kwargs["document"].input_file_content), account)

    async def test_v2_panel_does_not_accept_credentials_or_a_batch(self):
        request = dict(action="start_slava_new", batch=None)
        for field in ("nick", "password", "accounts", "endpoint", "count", "pairs"):
            with self.subTest(field=field), self.assertRaises(main.PanelError):
                await main.panel_action(self.shared, {**request, field: "unexpected"})
        self.assertNotIn("launch_task", self.shared)
        state = await main.panel_action(self.shared, request)
        self.assertEqual(state["total"], 1)
        await self.shared["launch_task"]
        self.assertTrue(self.shared["bots"][1]["new_account"])
        await main.stop_all(self.shared)
        self.send.assert_not_awaited()

    def test_quick_cannot_open_an_existing_local_profile(self):
        saved = rakbot.get_profile("1.1.1.1", 7777, "Existing_Test", "previous")
        before = saved.read_bytes()
        with self.assertRaises(FileExistsError):
            rakbot.launch("1.1.1.1", 7777, "Existing_Test", "auto", tutorial=True, quick=True)
        with self.assertRaises(ValueError):
            rakbot.launch("1.1.1.1", 7777, "Existing_Test", "existing", tutorial=True, quick=True)
        self.assertEqual(saved.read_bytes(), before)
        self.assertFalse(saved.with_name("pending.json").exists())

    async def test_unconfirmed_is_never_delivered(self):
        entry = await self.launch()
        self.assertTrue(entry["status"].with_name("pending.json").is_file())
        await main.shutdown(self.app)
        self.send.assert_not_awaited()

    async def test_saved_account_never_sent(self):
        rakbot.get_profile("1.1.1.1", 7777, "Alex_Test", "saved-secret")
        entry = await self.launch(quick=False, endpoint="1.1.1.1:7777",
                                  accounts=[dict(nick="Alex_Test", source="saved")])
        entry["status"].write_text('{"state":"authenticated","account_confirmed":true}')
        await main.stop_all(self.shared)
        self.send.assert_not_awaited()

    async def test_changed_profile_is_not_delivered(self):
        entry = await self.launch()
        account = self.confirm(entry)
        path = entry["status"].with_name("account.json")
        path.write_text(json.dumps(dict(account, port=8888)))
        await main.stop_all(self.shared)
        self.send.assert_not_awaited()
        self.assertEqual(entry["account_delivery"], "invalid")

    async def test_send_error_keeps_file_and_logs_no_secret(self):
        entry = await self.launch()
        account = self.confirm(entry)
        self.send.side_effect = TelegramError(account["password"])
        with self.assertLogs(main.__name__, level="WARNING") as logs:
            await main.shutdown(self.app)
        self.assertNotIn(account["password"], str(logs.output))
        self.assertEqual(entry["account_delivery"], "failed")
        self.assertEqual(json.loads(entry["status"].with_name("account.json").read_text()), account)
        self.send.assert_awaited_once()

    async def test_group_cannot_be_owner(self):
        os.environ["BOT_OWNER_ID"] = "-100"
        with self.assertRaisesRegex(ValueError, "BOT_OWNER_ID"):
            await main.init_panel(SimpleNamespace(bot_data={}, bot=AsyncMock()))
