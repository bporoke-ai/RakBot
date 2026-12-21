"""Offline checks for the Slava log and the owner-only JSON snapshot."""
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import main
from story_log import format_story_log
from story_reference import reference_matches
from story_report import slava_report


def log(details):
    return format_story_log(1, {"online": True}, details, True)


class SlavaLogTests(unittest.TestCase):
    def test_marker_route_and_waypoint_arrival(self):
        details = {
            "story_progress": {"stage": 10, "total": 28, "stage_id": "drive_style"},
            "story_route": {"leg": "drive_style.vehicle", "reference": "styling",
                            "index": 3, "total": 32, "remaining": 125.4, "goal": [3, 4, 5]},
            "story_gps": {"goal": [6, 7, 8]},
            "tutorial_trace": ["Движение завершено: arrived"],
        }
        text = main.tutorial_summary(details, True)
        self.assertIn("Стайлинг · точка 3/32", text)
        self.assertIn("Достигнута точка маршрута", text)
        self.assertNotIn("arrived", text)
        self.assertIn("Метка GPS · 6.00, 7.00, 8.00", log(details))
        self.assertIn("1000164969.mp4 · 3:04", log(details))
        details["story_gps"]["ambiguous"] = True
        self.assertIn("несколько меток", log(details))
        self.assertNotIn("6.00, 7.00, 8.00", log(details))

    def test_repeated_caption_lists_both_recorded_times(self):
        task = "{FF0000} Вернуться к Дяде Славе"
        self.assertEqual([m["at_seconds"] for m in reference_matches(task)], [20, 590])
        text = log({"tutorial_task": task})
        self.assertIn("0:20", text)
        self.assertIn("9:50", text)
        self.assertEqual(reference_matches("Войти в магазин «24/7»"), reference_matches("Войти в магазин 24/7"))
        self.assertFalse(reference_matches("Просто Дядя Слава"))

    def test_receipts_and_confirmed_tutorial_money_are_distinct(self):
        work = {"fuel_requested_liters": 5, "mine_wait_input": True}
        details = {"story_work": work}
        self.assertIn("квитанции пока нет", log(details))
        self.assertIn("шкале добычи", log(details))
        work.update(fuel_liters=5, fuel_cost=0, shift_rubles=160, ore_delivered_kg=10, ore_task_seen=True)
        self.assertIn("5 л за 0 руб.", log(details))
        self.assertIn("10 кг", log(details))
        self.assertIn("160 руб.", log(details))
        self.assertNotIn("шкале добычи", log(details))
        self.assertFalse(slava_report(details)["reward_verified"])
        finish = dict(stage="verified", owned_case_used=True, award_rubles=17000, award_xp=6, xp=6, rubles=17000)
        details["story_finish"] = finish
        for delta in (None, True, 0, 17001, 17000):
            finish["verified_money_delta"] = delta
            self.assertEqual(slava_report(details)["reward_verified"], delta == 17000)
            self.assertEqual("Баланс вырос" in log(details), delta == 17000)
        finish["xp"] = 7
        self.assertFalse(slava_report(details)["reward_verified"])

    def test_only_typed_allowlisted_fields_are_downloadable(self):
        details = dict(
            state="authenticated", tutorial_task="PRIVATE", account={"password": "PRIVATE"},
            failure={"code": "handshake_timeout", "stage": "PRIVATE", "reason": "PRIVATE"},
            tutorial_trace=["PRIVATE"], story_action_status="PRIVATE", nearby_labels=[{"text": "PRIVATE"}],
            character={"position": [1, 2, 3], "dialog": "PRIVATE", "target": ["PRIVATE", 2, 3]},
            story_progress={"stage": 4, "stage_id": "parking", "unmapped": "PRIVATE", "next_task": "PRIVATE"},
            story_shop={"events": ["PRIVATE"], "inside": True},
            story_medkit_result={"slot": 0, "before": 61.5, "confirmed": True, "raw": "PRIVATE"},
            story_work={"ore_delivered_kg": "PRIVATE", "fuel_next_task": 1, "shift_rubles": False},
            story_finish={"stage": "PRIVATE", "rubles": "PRIVATE"},
            story_styling={"sent": True, "closed": False, "price": "PRIVATE"},
            story_route={"leg": "PRIVATE", "reference": "PRIVATE", "remaining": float("nan")},
            map_icons={"7": {"type": 85, "style": 0, "position": [1, 2, 3], "extra": "PRIVATE"},
                       "8": {"type": 0, "style": 0, "position": [5, 6, 7]}},
            checkpoint=[0, 1, 2, 0.35], race_checkpoint={"type": 2, "radius": float("inf"), "raw": "PRIVATE"},
        )
        snapshot = json.loads(json.dumps(slava_report(details), allow_nan=False))
        self.assertNotIn("PRIVATE", str(snapshot))
        self.assertEqual(snapshot["character"], {"position": [1, 2, 3]})
        self.assertEqual(snapshot["story_medkit_result"], {"slot": 0, "before": 61.5, "confirmed": True})
        self.assertEqual(snapshot["story_styling"], {"sent": True, "closed": False})
        self.assertEqual(snapshot["map_icons"], {"7": [1, 2, 3]})
        self.assertEqual(snapshot["checkpoint"], [0, 1, 2, 0.35])
        self.assertEqual(snapshot["race_checkpoint"], {"type": 2})
        self.assertEqual(snapshot["story_work"], {})
        self.assertEqual(snapshot["story_finish"], {})
        self.assertTrue(snapshot["story_progress"]["unmapped"])


class ReportButtonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, BOT_OWNER_ID="41"))
        self.screen = self.enterContext(patch.object(main, "show_screen", new_callable=AsyncMock))
        self.read = self.enterContext(patch.object(main, "read_status", return_value={
            "state": "authenticated", "tutorial_task": "Ехать на заправку", "events": ["PRIVATE"],
        }))
        self.chat = SimpleNamespace(type="private", send_document=AsyncMock())
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=41), effective_chat=self.chat,
                                      callback_query=SimpleNamespace(data="b:batch:1:report", answer=AsyncMock()))
        process = Mock()
        process.poll.return_value = 1
        self.entry = dict(process=process, nick="PRIVATE", story=True, tutorial_enabled=True)
        self.context = SimpleNamespace(bot_data={"batch": "batch", "bots": {1: self.entry}}, user_data={})

    async def test_download_from_story_log(self):
        self.update.callback_query.data = "b:batch:1:tutorial"
        await main.button_callback(self.update, self.context)
        markup = self.screen.await_args.kwargs["reply_markup"]
        self.update.callback_query.data, = (b.callback_data for row in markup.inline_keyboard for b in row
                                            if b.text.endswith("Отчёт JSON"))
        await main.button_callback(self.update, self.context)
        self.chat.send_document.assert_awaited_once()
        output = self.chat.send_document.await_args.kwargs
        self.assertEqual(output["filename"], "slava_report.json")
        report = json.load(output["document"])
        self.assertNotIn("PRIVATE", output["caption"] + str(report))
        self.assertEqual(report["story_reference"][0]["at_seconds"], 230)

    async def test_reject_stale_disabled_or_non_private_callbacks(self):
        for owner, kind, batch, enabled in (
                (42, "private", "batch", True), (41, "group", "batch", True),
                (41, "private", "past", True), (41, "private", "batch", False)):
            self.update.effective_user.id = owner
            self.chat.type = kind
            self.context.bot_data["batch"] = batch
            self.entry["tutorial_enabled"] = enabled
            await main.button_callback(self.update, self.context)
        self.read.assert_not_called()
        self.chat.send_document.assert_not_awaited()

    async def test_missing_snapshot(self):
        self.read.return_value = {}
        await main.button_callback(self.update, self.context)
        self.assertIn("Данных для отчёта пока нет", self.screen.await_args.args[1])
        self.chat.send_document.assert_not_awaited()
