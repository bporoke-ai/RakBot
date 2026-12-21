"""Offline Slava subtitles, station handoff, vehicle hint and tutorial garage."""
import unittest
from unittest.mock import Mock, call, patch

from story_interfaces import StoryMenus
from story_styling import GARAGE


class Interface:
    INVENTORY, CASES, REWARD, SHOP_FOOD = 33, 73, 74, 3
    CALL_NOTIFICATION, NOTIFICATION, DIALOG_NPC, QUEST_TASK = 65, 13, 114, 39


CALL = dict(o=1, h="Дядя Слава", b="Ответить", t=7,
            s="Нажмите 'Ответить' для ответа на звонок дяди Славы.")
STATION = ("Алло! Ну что, на месте?", "Тогда канистру прикупи,", "А, и ремонтный набор не забудь!")
PROGRESS = dict(o=1, i="Прогресс сохранён", t=3, s=-1, b=0)


class SlavaMenuTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("time.monotonic", return_value=0))
        self.ui = StoryMenus()
        self.api = Mock()
        self.api.is_connected.return_value = True
        self.api.getbottargetposition.return_value = None
        self.api.getbotinterior.return_value = 1
        self.api.session.send_json.return_value = True

    def receive(self, iid, **data):
        self.ui.receive(iid, data, Interface)

    def send(self, kind, **kwargs):
        prompt = self.ui.next_prompt(0, **kwargs)
        self.assertIsNotNone(prompt)
        self.assertEqual(prompt.kind, kind)
        self.ui.start_prompt(prompt)
        return self.ui.sent_prompt(prompt, accepted=prompt.send(self.api) is not False)

    def answer(self, stage):
        self.ui.enter(stage)
        self.receive(39, c=1)
        self.receive(65, **CALL)
        self.send("call")
        self.api.send_call_notification_response.assert_called_with(notification_type=7, button=1)
        self.receive(65, **CALL)
        self.assertIsNone(self.ui.next_prompt())

    def subtitle(self, line, duration=3):
        self.receive(114, o=1, t="Дядя Слава: " + line, d=duration)

    def test_five_calls_and_thirteen_ordered_subtitles(self):
        for stage, lines in (
            ("leave_fuel", STATION),
            ("enter_second_car", ("Алло! Слушай, а как у тебя с деньгами?", "Вот что, если хочешь заработать")),
            ("drive_arzamas", ("Алло! Там на шахте мой приятель работает.",
                              "Если что, он тебя всегда пристроит", "Хороший бригадир,")),
            ("exit_mine", ("Алло! Ну как, ручонки с коленками", "Ладно, возвращайся,")),
            ("enter_return_car", ("Алло! Учти, что работы у нас разной много.",
                                  "Да и где потратить заработанное", "Хочешь тебе — машина,")),
        ):
            self.answer(stage)
            self.assertFalse(self.ui.station_call_started)
            for index, line in enumerate(lines):
                self.subtitle(line)
                self.assertEqual(self.ui.station_call_started, stage == "leave_fuel")
                self.assertEqual(self.ui.station_walk_ready, stage == "leave_fuel" and index > 0)
                self.assertFalse(self.ui.station_call_complete)
                start = self.clock.return_value
                self.clock.return_value = start + 2.9
                self.subtitle(line)
                self.assertIsNone(self.ui.next_prompt())
                self.clock.return_value = start + 3
                self.send("line")
                self.subtitle(line)
                self.assertIsNone(self.ui.next_prompt())
            self.assertIn("завершён", self.ui.late_call_status)
            self.assertEqual(self.ui.station_call_complete, stage == "leave_fuel")
            if stage == "leave_fuel":
                self.assertTrue(self.ui.station_walk_ready)
                self.ui.enter("canister")
                self.assertFalse(self.ui.station_call_complete)
                self.assertIsNone(self.ui.late_call_status)
        self.assertEqual(self.api.send_call_notification_response.call_count, 5)
        self.assertEqual(self.api.session.send_json.call_args_list,
                         [call(114, {"c": 1}, packet_name="interface_npc_dialog_response")] * 13)

    def test_late_call_offer_replaced_expired_or_outside_hidden_context(self):
        self.ui.enter("exit_mine")
        for fields in ({"c": 1}, {"t": True}, {"s": "Подтвердите"}, {"h": "Другой"}, {"b": "Купить"}):
            self.receive(65, **CALL)
            self.receive(65, **dict(CALL, **fields))
            self.assertIsNone(self.ui.next_prompt())
        self.receive(39, c=1)
        self.receive(65, **CALL)
        self.clock.return_value = 11
        self.assertIsNone(self.ui.next_prompt())
        self.receive(39, c=1)
        self.clock.return_value = 31
        self.receive(65, **CALL)
        self.assertFalse(self.ui.context_active)
        self.assertIsNone(self.ui.next_prompt())
        self.receive(39, o=1)
        self.assertTrue(self.ui.context_active)

    def test_short_call_banner_and_original_subtitles(self):
        for stage, lines in (
            ("leave_fuel", ("Ну что, на месте? И даже толкать не пришлось!",
                            "Тогда канистру прикупи", "И ремонтный набор не забудь")),
            ("enter_second_car", ("Слушай, а как у тебя с деньгами?", "Если хочешь заработать")),
        ):
            self.ui.enter(stage)
            self.receive(65, o=1, h="Дядя Слава", b="Ответить", t=7)
            self.send("call")
            for line in lines:
                self.subtitle(line)
                self.clock.return_value += 3
                self.send("line")
            self.assertEqual(self.ui.line_counts[stage], len(lines))

    def test_close_and_next_line_during_send_keep_the_correct_order(self):
        self.answer("leave_fuel")
        self.subtitle(STATION[0])
        self.clock.return_value = 3
        self.api.session.send_json.side_effect = lambda *a, **k: self.receive(114, c=1) or True
        self.assertFalse(self.send("line"))
        self.assertEqual(self.ui.line_counts["leave_fuel"], 1)
        self.assertTrue(self.ui.station_walk_ready)
        self.subtitle(STATION[1])
        self.clock.return_value = 6
        self.api.session.send_json.side_effect = lambda *a, **k: self.subtitle(STATION[2]) or True
        self.assertFalse(self.send("line"))
        self.assertEqual(self.ui.line_counts["leave_fuel"], 2)
        self.assertIsNone(self.ui.next_prompt())
        self.clock.return_value = 9
        self.api.session.send_json.side_effect = lambda *a, **k: self.ui.enter("canister") or True
        self.assertTrue(self.send("line"))
        self.assertIsNone(self.ui.next_prompt())
        self.assertFalse(self.ui.station_call_complete)
        self.assertEqual(self.api.session.send_json.call_count, 3)

    def test_failed_line_discards_a_synchronously_received_successor(self):
        self.answer("leave_fuel")
        self.subtitle(STATION[0])
        self.clock.return_value = 3
        self.api.session.send_json.side_effect = lambda *a, **k: self.subtitle(STATION[1]) or False
        self.assertFalse(self.send("line"))
        self.clock.return_value = 8
        self.assertIsNone(self.ui.next_prompt())
        self.assertFalse(self.ui.station_walk_ready)
        self.assertFalse(self.ui.station_call_complete)

    def test_canister_race_needs_successful_last_station_line(self):
        for count, accepted, stage in ((1, True, "canister"), (3, False, "canister"),
                                       (3, True, "drive_arzamas")):
            with self.subTest(count=count, accepted=accepted, stage=stage):
                self.answer("leave_fuel")
                self.api.session.send_json.side_effect = None
                for line in STATION[:count - 1]:
                    self.subtitle(line)
                    self.clock.return_value += 3
                    self.send("line")
                self.subtitle(STATION[count - 1])
                self.clock.return_value += 3
                self.api.session.send_json.side_effect = lambda *a, **k: self.ui.enter(stage) or accepted
                self.assertFalse(self.send("line"))
                self.assertFalse(self.ui.station_call_complete)

    def test_only_current_valid_line_and_successful_replies_unlock_station(self):
        self.ui.enter("leave_fuel")
        self.subtitle(STATION[0])
        self.assertFalse(self.ui.station_call_started)
        self.answer("leave_fuel")
        self.subtitle(STATION[1])
        self.assertFalse(self.ui.station_call_started)
        for value in (True, 0, -1, 16, float("nan")):
            self.subtitle(STATION[0], value)
            self.assertFalse(self.ui.station_call_started)
        self.subtitle(STATION[0])
        self.receive(114, c=1)
        self.clock.return_value = 4
        self.assertIsNone(self.ui.next_prompt())
        self.api.session.send_json.side_effect = [True, True, False]
        for line in STATION:
            self.subtitle(line)
            self.clock.return_value += 3
            self.send("line")
        self.assertFalse(self.ui.station_call_complete)
        self.clock.return_value = 30
        self.assertFalse(self.ui.station_call_started)
        self.assertIn("30", self.ui.late_call_status)

    def test_new_task_cancels_unsent_lines_and_late_replies(self):
        self.answer("enter_second_car")
        self.subtitle("Алло! Учти, что работы у нас разной много.")
        self.clock.return_value = 4
        self.assertIsNone(self.ui.next_prompt())
        self.subtitle("Алло! Слушай, а как у тебя с деньгами?")
        self.ui.enter("drive_arzamas")
        self.clock.return_value = 8
        self.assertIsNone(self.ui.next_prompt())
        self.assertIsNone(self.ui.late_call_status)

    def test_vehicle_guide_crosses_two_captions_without_duplicate_close(self):
        self.ui.enter("parking")
        self.receive(87, o=1, id=21)
        self.ui.enter("enter_first")
        self.clock.return_value = 2.6
        self.receive(87, o=1, id=21, page=1)
        self.assertIsNone(self.ui.next_prompt(0, frozen=False))
        self.clock.return_value = 2.7
        self.send("guide", frozen=True)
        self.ui.enter("start_engine")
        self.assertTrue(self.ui.shop_guide_pending)
        self.clock.return_value = 5.5
        self.assertIsNone(self.ui.next_prompt(0, frozen=False))
        self.assertFalse(self.ui.shop_guide_pending)
        self.api.session.send_json.assert_called_once_with(87, {"c": 1}, packet_name="interface_vehicle_hint_close")
        self.receive(13, o=1, t=5, k=">>", s=4, b=0, i="Двигатель автомобиля выключен")
        self.assertIsNone(self.ui.next_prompt())

    def test_vehicle_guide_retries_bounded_until_close_or_unfreeze(self):
        self.ui.enter("enter_first")
        self.receive(87, o=1, id=21)
        for instant in (3, 6, 9):
            self.clock.return_value = instant
            self.send("guide", frozen=True)
        self.clock.return_value = 15
        self.assertIsNone(self.ui.next_prompt(0, frozen=True))
        self.assertTrue(self.ui.shop_guide_pending)
        self.receive(87, c=1, id=21)
        self.assertFalse(self.ui.shop_guide_pending)

    def test_station_hint_delayed_and_gift_has_own_controller(self):
        self.ui.enter("drive_fuel")
        self.receive(87, o=1, id=2)
        self.clock.return_value = 2.9
        self.assertIsNone(self.ui.next_prompt())
        self.clock.return_value = 3
        self.send("guide")
        self.api.session.send_json.assert_called_once_with(87, {"c": 1}, packet_name="interface_tutorial_hint_close")
        self.ui.enter("gift")
        self.receive(87, o=1, id=3)
        self.clock.return_value = 10
        self.assertIsNone(self.ui.next_prompt())

    def test_garage_requires_arrival_and_distinguishes_both_notices(self):
        self.ui.enter("drive_style")
        self.ui.garage.progress(PROGRESS, (0, 0, 0), True)
        self.receive(13, **PROGRESS)
        self.receive(28, o=1)
        self.assertIsNone(self.ui.garage.opened)
        self.clock.return_value = 4
        self.assertIsNone(self.ui.next_prompt())
        self.receive(13, **dict(PROGRESS, i="Цель изменена"))
        self.ui.garage.progress(PROGRESS, GARAGE, True)
        self.receive(13, **PROGRESS)
        self.clock.return_value = 7
        self.send("style_goal")
        self.assertIsNone(self.ui.next_prompt())
        self.clock.return_value = 7.5
        self.send("style_progress")
        self.assertEqual(self.api.session.send_json.call_args_list, [
            call(13, {"b": b, "s": -1, "t": 1}, packet_name="interface_notification_response") for b in (1, 0)])

    def test_free_paint_and_after_call_wait_for_garage_exit(self):
        self.ui.enter("drive_style")
        garage = self.ui.garage
        garage.progress(PROGRESS, GARAGE, True)
        self.receive(28, o=1, price=50)
        self.receive(28, price=0)
        garage.tick(self.api, 4, lambda: True)
        self.api.session.send_json.assert_not_called()
        self.clock.return_value = 5
        self.receive(28, o=1, m=200, n="Нива")
        self.api.getbotinterior.return_value = 0
        garage.tick(self.api, 8, lambda: True)
        self.api.session.send_json.assert_not_called()
        self.api.getbotinterior.return_value = 1
        for now in (8, 9):
            garage.tick(self.api, now, lambda: True)
        self.api.session.send_json.assert_called_once_with(28, {"d": "FF000000", "m": 0, "t": 1},
                                                          packet_name="interface_tutorial_paint")
        self.receive(28, c=1)
        self.receive(65, o=1, h="Дядя Слава", b="Ответить", t=2)
        self.assertIsNone(self.ui.next_prompt(0))
        self.clock.return_value += 1
        self.assertIsNone(self.ui.next_prompt(1))
        self.send("call")
        for line in ("Алло! Блин, я же совсем забыл!", "Там в “Ласточке” бензина – что воробей напрыскал.",
                     "Срочно езжай на заправку, а то встанешь посередине дороги!"):
            self.subtitle(line)
            self.clock.return_value += 3
            self.send("line")
        self.assertEqual(self.ui.line_counts["after_paint"], 3)


if __name__ == "__main__":
    unittest.main()
