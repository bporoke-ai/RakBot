"""Offline Telegram, menu, path and game progression tests. No external traffic."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import main
import rakbot
from slava_routes import ALTERNATE_SPAWN, ROUTES, SpawnApproach, locate
from story_actions import StoryActions
from story_guard import MILESTONES, StoryGuard
from story_log import format_story_log
from story_interfaces import MenuControls
from tutorial import npc_answer, slava_interaction_ready, APPROACH_TASK


class TelegramStoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(rakbot, "DATA", Path(tmp.name)))
        self.enterContext(patch.object(rakbot, "launch", side_effect=AssertionError("Unexpected client launch")))
        self.enterContext(patch.dict(os.environ, {"BOT_OWNER_ID": "41"}, clear=True))
        self.send = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "proxy_enabled", return_value=False))
        self.enterContext(patch.object(main, "resource_snapshot", return_value=None))
        self.ctx = SimpleNamespace(user_data={}, bot_data={}, args=[])
        msg = SimpleNamespace(text="", delete=AsyncMock())
        self.progress = SimpleNamespace(text="start", edit_text=AsyncMock())
        chat = SimpleNamespace(type="private", send_message=AsyncMock(return_value=self.progress))
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=41), effective_chat=chat,
                                      effective_message=msg, message=msg, callback_query=None)
        self.data = self.ctx.user_data

    async def button(self, action):
        query = SimpleNamespace(data=action, answer=AsyncMock())
        self.update.callback_query = query
        await main.button_callback(self.update, self.ctx)
        self.update.callback_query = None
        return query

    async def write(self, *values):
        for value in values:
            self.update.message.text = value
            await main.receive_text(self.update, self.ctx)

    async def test_private_only(self):
        self.update.effective_chat.type = "group"
        await self.button("mode:slava")
        self.assertFalse(self.data)
        self.update.effective_chat.type = "private"
        self.update.effective_user.id = 42
        await self.button("mode:slava")
        self.assertFalse(self.data)

    async def test_five_mixed_accounts(self):
        story = [button for row in main.menu().inline_keyboard for button in row
                 if button.text == "Сюжет Дяди Славы"]
        self.assertEqual(len(story), 1)
        await self.button(story[0].callback_data)
        self.assertEqual(self.data["step"], "ip")
        await self.write("1.1.1.1:7777")
        self.assertEqual(self.data["step"], "count")
        buttons = self.send.call_args.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([b.text for b in buttons], list("12345"))
        await self.write("0", "6", "-2", "Test_First")
        self.assertNotIn("count", self.data)
        self.assertEqual(self.data["accounts"], [])
        await self.button(buttons[-1].callback_data)
        self.assertEqual(self.data["count"], 5)
        self.assertEqual(self.data["step"], "nick")
        await self.write("Test_First", "-", "test_first")
        self.assertEqual(self.data["step"], "nick")
        self.assertEqual(self.data["accounts"], [("Test_First", "-")])
        await self.write("Test_Second", "example-only", "Test_Third", "-", "Test_Fourth", "-")
        self.assertNotIn("launch_task", self.ctx.bot_data)
        rakbot.get_profile("1.1.1.1", 7777, "Test_Fifth", "sample")
        await self.write("Test_Fifth")
        saved = self.send.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
        # Simulate the launch deadlines without waiting or contacting a game server.
        proc = Mock(pid=os.getpid())
        proc.poll.return_value = None
        path = rakbot.DATA / "status.json"
        path.write_text(json.dumps({"state": "authenticated"}))
        clock = Mock()
        clock.time.side_effect = range(0, 5000, 20)
        with (patch.object(rakbot, "launch", return_value=(proc, path)) as launch,
              patch.object(main, "read_state", return_value="authenticated"),
              patch.object(main.asyncio, "get_running_loop", return_value=clock),
              patch.object(main.asyncio, "to_thread", new=AsyncMock(side_effect=lambda fn, *a: fn(*a)))):
            await self.button(saved.callback_data)
            await self.ctx.bot_data["launch_task"]
        self.assertEqual(launch.call_count, 5)
        self.assertEqual([c.args[3:5] for c in launch.call_args_list],
                         [("auto", None), ("existing", "example-only"), ("auto", None),
                          ("auto", None), ("existing", None)])
        self.assertTrue(all(c.args[:2] == ("1.1.1.1", 7777) and c.args[-1] is True
                            for c in launch.call_args_list))
        self.assertFalse(self.data)
        self.assertEqual(len(self.ctx.bot_data["bots"]), 5)
        self.assertNotIn("example-only", str(self.send.call_args_list))
        self.assertEqual(self.update.message.delete.await_count, 4)

    async def test_stale_buttons_and_single_login(self):
        await self.button("mode:slava")
        await self.write("1.1.1.1", "0")
        self.assertEqual(self.data["step"], "port")
        await self.write("7777")
        self.assertEqual(self.data["step"], "count")
        old = self.send.call_args.kwargs["reply_markup"].inline_keyboard[0][-1].callback_data
        await self.write("2", "Test_Player", "-", "Test_Other")
        await self.button("menu")
        self.assertFalse(self.data)
        self.assertNotIn("launch_task", self.ctx.bot_data)
        await self.button("mode:slava")
        await self.write("1.1.1.1:7777")
        with patch.object(main, "launch_accounts", new_callable=AsyncMock) as launch:
            await self.button(old)
            self.assertNotIn("count", self.data)
            await self.write("1")
            self.assertEqual(self.data["count"], 1)
            await self.write("NoUnderscore", "Bad_123", "Too_Many_Parts")
            self.assertEqual(self.data["step"], "nick")
            await self.write("Test_New")
            self.assertEqual(self.data["step"], "password")
            launch.assert_not_awaited()
            await self.write("demo-pass")
            launch.assert_awaited_once()
            self.assertEqual(self.data["accounts"], [("Test_New", "demo-pass")])

    async def test_one_message_per_account_deletes_credentials(self):
        await self.button("mode:slava")
        await self.write("1.1.1.1:7777", "2", "Invalid Name")
        self.assertEqual(self.data["step"], "nick")
        self.assertEqual(self.data["accounts"], [])
        self.update.message.delete.reset_mock()
        with patch.object(main, "launch_accounts", new_callable=AsyncMock) as launch:
            await self.write("Test_First demo-only-password")
            self.assertEqual(self.data["step"], "nick")
            self.update.message.delete.assert_awaited_once()
            launch.assert_not_awaited()
            await self.write("Test_Second -")
            launch.assert_awaited_once()
            self.assertEqual(self.data["accounts"], [("Test_First", "demo-only-password"), ("Test_Second", "-")])
        self.assertEqual(self.update.message.delete.await_count, 2)
        self.assertNotIn("demo-only-password", str(self.send.call_args_list))
        self.assertNotIn("demo-only-password", str(self.update.effective_chat.send_message.call_args_list))

    async def test_saved_password_button_belongs_to_current_bot(self):
        for nick in ("Test_First", "Test_Second"):
            rakbot.get_profile("1.1.1.1", 7777, nick, "sample")
        await self.button("mode:slava")
        await self.write("1.1.1.1:7777", "2", "Test_First")
        first = self.send.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await self.button(first)
        await self.write("Test_Second")
        second = self.send.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        with patch.object(main, "launch_accounts", new_callable=AsyncMock) as launch:
            await self.button(first)
            launch.assert_not_awaited()
            self.assertEqual(self.data["pending_nick"], "Test_Second")
            await self.button(second)
            launch.assert_awaited_once()
            self.assertEqual(self.data["accounts"], [("Test_First", None), ("Test_Second", None)])

    async def test_retry_server_and_credentials_before_single_registration(self):
        await self.button("mode:slava")
        await self.write("1.1.1.1:65536", "8.8.8.8:7777")
        self.assertEqual((self.data["ip"], self.data["port"]), ("8.8.8.8", 7777))
        await self.write("1")
        with patch.object(main, "launch_accounts", new_callable=AsyncMock) as launch:
            await self.write("Test_First -\nTest_Other -")
            self.assertEqual(self.data["step"], "nick")
            await self.write("Test_First " + "x" * 129, "  ")
            self.assertEqual(self.data["step"], "password")
            self.assertEqual(self.data["accounts"], [])
            launch.assert_not_awaited()
            await self.write("-")
            launch.assert_awaited_once()
            self.assertEqual(self.data["accounts"], [("Test_First", "-")])

    async def test_other_modes_keep_their_original_order(self):
        with patch.object(main, "launch_accounts", new_callable=AsyncMock) as launch:
            await self.button("mode:existing")
            await self.write("1.1.1.1", "7777", "Test_Login", "example-only")
            launch.assert_awaited_once()
            self.assertEqual(self.data["accounts"], [("Test_Login", "example-only")])
            launch.reset_mock()
            await self.button("mode:auto")
            self.assertEqual(self.data["step"], "count")
            await self.write("1", "1.1.1.1", "7777")
            launch.assert_awaited_once()
            self.assertEqual(len(self.data["accounts"]), 1)
            self.assertIsNone(self.data["accounts"][0][1])

    async def test_password_is_only_shown_for_confirmed_registration(self):
        path = rakbot.get_profile("1.1.1.1", 7777, "Test_Player", "dummy-value")
        status = path.with_name("status.json")
        entry = dict(story=True, registering=True, status=status, nick="Test_Player")
        with patch.object(main, "format_status", return_value="Бот\n🌐 Подключение\n"):
            self.assertNotIn("dummy-value", main.format_private_status(1, entry))
            status.write_text('{"account_confirmed":true}')
            self.assertIn("dummy-value", main.format_private_status(1, entry))
            entry["registering"] = False
            self.assertNotIn("dummy-value", main.format_private_status(1, entry))

    async def test_bot_max_caps_without_raising_story_limit(self):
        for value, expected in [("2", 2), ("9", 5)]:
            os.environ["BOT_MAX"] = value
            self.assertEqual(main.mode_limit("slava"), expected)
            await self.button("mode:slava")
            await self.write("1.1.1.1:7777")
            buttons = self.send.call_args.kwargs["reply_markup"].inline_keyboard[0]
            self.assertEqual([b.text for b in buttons], [str(i) for i in range(1, expected + 1)])
            await self.write(str(expected + 1))
            self.assertEqual(self.data["step"], "count")


class StoryTests(unittest.TestCase):
    def test_all_spawn_routes_and_change_after_intro(self):
        api = Mock()
        api.getbotinterior.return_value = 0
        api.getbotsyncstate.return_value = "onfoot"
        api.getbottargetposition.return_value = None
        api.MoveToCoord.return_value = 1
        approach = SpawnApproach()
        for i, route in enumerate((*ROUTES, ALTERNATE_SPAWN, ROUTES[3]), 1):
            api.getbotposition.return_value = route.spawn
            self.assertEqual(locate(route.spawn)[0], route)
            for step in route.steps:
                approach.tick(api, spawn=i, enabled=True)
                self.assertEqual(api.MoveToCoord.call_args.args, step)
                api.getbotposition.return_value = step
            for _ in range(2):
                approach.tick(api, spawn=i, enabled=True)
            self.assertTrue(approach.ready, route)
            labels = [{"text": "Дядя Слава", "position": route.goal}]
            self.assertTrue(slava_interaction_ready(APPROACH_TASK, {}, labels, route.goal, approach.goal))
            self.assertFalse(slava_interaction_ready(APPROACH_TASK, {}, [], route.goal, approach.goal))
        self.assertIsNone(locate((0, 0, 0)))

    def test_intro_requires_exact_npc_and_choice(self):
        for label in ("Согласиться", "Продолжить"):
            choices = [{"key": 4, "text": "Отказаться"}, {"key": 7, "text": label}]
            self.assertEqual(npc_answer(None, "Дядя Слава", choices), 7)
            self.assertIsNone(npc_answer(None, "Дядя Михалыч", choices))
            self.assertIsNone(npc_answer(None, "Дядя Слава", choices + choices))
            self.assertIsNone(npc_answer("Купить аптечку", "Дядя Слава", choices))
        self.assertEqual(npc_answer(APPROACH_TASK, "Дядя Слава | Обучение",
                                    [{"key": 0, "text": "Хорошо"}]), 0)

    def test_full_order_and_explicit_completion(self):
        guard = StoryGuard()
        message = "Поздравляем! Ты успешно завершил стартовое обучение."
        self.assertFalse(guard.confirm_completion(message))
        for m in MILESTONES:
            guard.observe(m["task"].replace("'24/7'", "24/7"))
            self.assertEqual(guard.snapshot()["stage_id"], m["id"])
            self.assertTrue(guard.allowed, m)
            if m["id"] == "drive_shop":
                guard.observe("Войти в магазин 24/7")
                self.assertTrue(guard.allowed)
        self.assertFalse(guard.confirm_completion("Подарок получен"))
        self.assertTrue(guard.confirm_completion(message))
        self.assertFalse(guard.allowed)
        self.assertFalse(guard.confirm_completion(message))
        status = {"story_progress": guard.snapshot()}
        log = format_story_log(1, {"online": True}, status, True)
        self.assertIn("28/28", log)
        self.assertIn("Обучение пройдено", log)

    def test_free_reward_requires_confirmed_zero_and_is_not_repeated(self):
        actions = StoryActions()
        api = Mock()
        actions.tick_free_gift(api, "return_final", 0)
        for seconds in (1, -1, None, False, "0"):
            actions.tick_free_gift(api, "gift", seconds)
        api.GetFreeReward.assert_not_called()
        actions.tick_free_gift(api, "gift", 0)
        actions.tick_free_gift(api, "gift", 0)
        api.GetFreeReward.assert_called_once_with()
        api.CaseOpen.assert_not_called()

    def test_gift_button_needs_unique_live_label(self):
        actions = StoryActions()
        api = Mock()
        api.gettextdraw.return_value = {"selectable": True, "text": "Получить"}
        draws = {22: ("Получить", True)}
        actions.tick_gift_button(api, "return_final", draws)
        actions.tick_gift_button(api, "gift", {**draws, 23: ("Получить", True)})
        api.gettextdraw.return_value["price"] = 100
        actions.tick_gift_button(api, "gift", draws)
        api.sendClickTextdraw.assert_not_called()
        api.gettextdraw.return_value["price"] = 0
        actions.tick_gift_button(api, "gift", draws)
        actions.tick_gift_button(api, "gift", draws)
        api.sendClickTextdraw.assert_called_once_with(22)

    def test_fill_and_payment_are_separate(self):
        actions = StoryActions()
        api = Mock()
        draws = {30: ("Оплатить", True), 31: ("Полный бак", True)}
        api.gettextdraw.side_effect = lambda key: {"selectable": True, "text": draws[key][0]}
        menu = dict(open=True, currency="RUB_GAME", recommended="АИ-95", selected="АИ-95",
                    liters=0, full_liters=112, unit_price=25, total=0,
                    full_tank={"textdraw_id": 31}, pay={"textdraw_id": 30})
        controls = MenuControls(api, menu, draws, lambda: True)
        actions.tick_fuel(controls, "refuel", menu, True)
        actions.tick_fuel(controls, "refuel", menu, True)
        api.sendClickTextdraw.assert_called_once_with(31)
        menu.update(liters=112, total=3000)
        actions.tick_fuel(controls, "refuel", menu, True)
        api.sendClickTextdraw.assert_called_once_with(31)
        menu.update(total=2800)
        actions.tick_fuel(controls, "refuel", menu, True)
        actions.tick_fuel(controls, "refuel", menu, True)
        self.assertEqual([c.args[0] for c in api.sendClickTextdraw.call_args_list], [31, 30])
