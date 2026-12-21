"""Checks for the station call and the purchase leading to the second shop."""
import unittest
from unittest.mock import Mock, patch

from story_actions import StoryActions
from story_interfaces import StoryMenus
from story_station import PUMP, STATION, StationStop, tutorial_offer


class Ids:
    INVENTORY, REWARD, CASES, SHOP_FOOD = 33, 74, 73, 3
    CALL_NOTIFICATION, DIALOG_NPC, NOTIFICATION = 65, 114, 13


OFFER = dict(o=1, r=1, m=112, v=1, ma=[25] * 5,
             h="Рекомендуемый тип топлива: [color=#ffc700]95[/color]")


class StationTests(unittest.TestCase):
    def setUp(self):
        self.actions = StoryActions()
        self.api = Mock()
        self.api.session.connected = self.api.session.sync.enabled = True
        self.api.session.players.bot.frozen = False
        self.api.getbotinterior.return_value = 0
        self.api.getbotsyncstate.return_value = "vehicle"
        self.api.getbotposition.return_value = STATION
        self.api.getbottargetposition.return_value = None
        self.api.getbotmoney.return_value = 150
        self.ui = StoryMenus()

    def test_offer_valid_only_for_the_recorded_fuel_and_price_range(self):
        for bad in (dict(o=0), dict(c=1), dict(ma=[1, 26, 3, 4, 5]), dict(m=0), dict(v=0),
                    dict(h="Рекомендуемый тип топлива: 98"), dict(r=True), dict(r=0),
                    dict(premium=True), dict(currency="BC"), dict(ma=[1, -1, 3, 4, 5])):
            self.assertIsNone(tutorial_offer(dict(OFFER, **bad), 0))
        self.assertEqual(tutorial_offer(dict(OFFER, m=4), 5), (5, 3, 75))

    def test_stale_offer_insufficient_balance_wrong_position_and_changed_menu(self):
        self.actions.enter("refuel")
        station = self.ui.station
        station.offer = tutorial_offer(OFFER, 0)
        def tick():
            self.actions.tick_station_offer(self.api, station, lambda: True)
        with patch("time.monotonic", return_value=11) as now:
            tick()
            now.return_value = 5
            self.api.getbotmoney.return_value = 124
            tick()
            self.api.getbotmoney.return_value = 125
            self.api.getbotposition.return_value = (0, 0, 1)
            tick()
            self.api.getbotposition.return_value = STATION
            self.api.getbotsyncstate.return_value = "onfoot"
            tick()
            self.api.getbotsyncstate.return_value = "vehicle"
            self.actions.config["fuel_max_cost"] = 100
            tick()
            self.actions.config["fuel_max_cost"] = 125
            def close():
                station.offer = None
                return True
            self.actions.tick_station_offer(self.api, station, close)
            self.api.session.send_json.assert_not_called()
            station.offer = tutorial_offer(OFFER, 5)
            for _ in range(2):
                tick()
        self.api.session.send_json.assert_called_once_with(
            2, {"f": 1, "t": 0, "v": 5}, packet_name="interface_tutorial_fuel")

    def test_call_and_task_can_overlap_but_neither_alone_allows_purchase(self):
        for task_first in (True, False):
            stop = StationStop()
            stop.answered(0)
            self.assertTrue(stop.wait("leave_fuel", True, 1))
            self.assertIsNone(stop.wait("leave_fuel", False, 1))
            first, second = (stop.canister_task, stop.finished) if task_first else (stop.finished, stop.canister_task)
            first(10)
            self.assertFalse(stop.can_buy)
            second(11)
            self.assertTrue(stop.can_buy)
            self.assertIsNone(stop.wait("canister", True, 80))
        stop.answered(100)
        stop.finished(105)
        stop.canister_task(131)
        self.assertFalse(stop.can_buy)

    def test_wrong_call_or_rejected_line_cannot_enable_purchase(self):
        self.ui.enter("leave_fuel")
        with patch("time.monotonic", return_value=0) as now:
            self.ui.receive(65, dict(o=1, t=1, h="Михалыч", b="Ответить", s="Звонок Михалыча"), Ids)
            self.assertIsNone(self.ui.next_prompt(0))
            self.ui.receive(65, dict(o=1, t=2, h="Дядя Слава", b="Ответить"), Ids)
            self.ui.start_prompt(self.ui.next_prompt(0))
            for text in ("Алло! Ну что, на месте?", "Тогда канистру прикупи", "А, и ремонтный набор не забудь"):
                self.ui.receive(114, dict(o=1, d=2, t="Дядя Слава: " + text), Ids)
                now.return_value += 2
                prompt = self.ui.next_prompt(0)
                self.ui.start_prompt(prompt)
                if now.return_value < 6:
                    self.ui.sent_prompt(prompt)
                else:
                    self.ui.failed_prompt(prompt, "Ошибка")
            self.ui.enter("canister")
            self.assertFalse(self.ui.station.can_buy)

    def test_pump_requires_unique_pickup_and_fresh_dialog(self):
        self.actions.enter("canister")
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getbotposition.return_value = PUMP
        row = dict(model_id=1650, spawn_type=23, **dict(zip("xyz", PUMP)))
        station = self.ui.station
        self.api.getallpickups.return_value = {83: row}
        def tick():
            self.actions.tick_pump(self.api, station, lambda: True)
        tick()
        station.answered(1)
        station.finished(10)
        station.canister_task(11)
        self.api.getallpickups.return_value = {83: row, 99: row}
        tick()
        self.api.SendPickup.assert_not_called()
        self.api.getallpickups.return_value = {83: row}
        tick()
        tick()
        self.api.SendPickup.assert_called_once_with(83)
        menu = dict(dialog_id=1, dialog_style=0, dialog_title="Покупка канистры",
                    dialog_info="Канистра на этой заправке стоит 500 руб Вы хотите купить ее?",
                    dialog_button1="Да", dialog_button2="Нет")
        self.api.GetDialog.return_value = menu
        self.actions.tick_dialog(self.api, "canister", menu)
        self.actions.shop_dialog_shown("canister", *menu.values())
        self.api.getbotposition.return_value = (0, 0, 1)
        self.actions.tick_dialog(self.api, "canister", menu)
        self.api.SendDialogResponse.assert_not_called()
        self.api.getbotposition.return_value = PUMP
        self.actions.tick_dialog(self.api, "canister", menu)
        self.api.SendDialogResponse.assert_called_once_with(r=1, i="")
