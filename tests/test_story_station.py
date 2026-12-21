"""Checks for the station call and the purchase leading to the second shop."""
import unittest
from unittest.mock import Mock, patch

from story_actions import StoryActions
from story_interfaces import StoryMenus
from story_routes import routes
from story_shop import SECOND_DOOR, ShopVisit
from story_station import PUMP, STATION, StationStop, canister_pickup, tutorial_offer


class Ids:
    INVENTORY, REWARD, CASES, SHOP_FOOD = 33, 74, 73, 3
    CALL_NOTIFICATION, DIALOG_NPC, NOTIFICATION = 65, 114, 13


OFFER = dict(o=1, r=1, m=112, v=1, ma=[25] * 5,
             h="Рекомендуемый тип топлива: [color=#ffc700]95[/color]")
CANISTER_MENU = dict(dialog_id=0, dialog_style=0, dialog_title="{FFCD00}Покупка канистры",
                     dialog_info="{FFFFFF}Канистра на этой заправке стоит 500 руб\nВы хотите купить ее?",
                     dialog_button1="Да", dialog_button2="Нет")


def pickup(model=1650, position=PUMP):
    return dict(model_id=model, spawn_type=23, **dict(zip("xyz", position)))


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
        self.api.GetDialog.return_value = None
        self.ui = StoryMenus()

    def at_canister(self):
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getbotposition.return_value = (2240.91, -1783.65, 21.76)
        self.api.getallpickups.return_value = {2048: pickup()}
        self.api.GetDialog.return_value = CANISTER_MENU
        station = self.ui.station
        station.answered(0)
        station.finished(18)
        station.canister_task(18.03)
        return station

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

    def test_early_task_keeps_the_last_station_line_and_its_original_deadline(self):
        self.ui.enter("leave_fuel")
        with patch("time.monotonic", return_value=0) as now:
            self.ui.receive(65, dict(o=1, t=2, h="Дядя Слава", b="Ответить"), Ids)
            self.ui.start_prompt(self.ui.next_prompt(0))
            for seconds, text in ((7, "Алло! Ну что, на месте?"), (5, "Тогда канистру прикупи"),
                                  (6, "А, и ремонтный набор не забудь!")):
                self.ui.receive(114, dict(o=1, d=seconds, t="Дядя Слава: " + text), Ids)
                now.return_value += seconds - 0.1
                if seconds == 6:
                    self.ui.enter("canister")
                    self.assertFalse(self.ui.station.can_buy)
                    self.assertTrue(self.ui.station.wait("canister", True, now.return_value))
                self.assertIsNone(self.ui.next_prompt(0))
                now.return_value += 0.1
                line = self.ui.next_prompt(0)
                self.ui.start_prompt(line)
                line.send(self.api)
                self.ui.sent_prompt(line)
        self.assertTrue(self.ui.station.can_buy)
        self.assertEqual(self.api.session.send_json.call_count, 3)
        self.assertIsNone(self.ui.next_prompt(0))

    def test_automatic_dialog_before_worker_tick_stops_at_the_recorded_position(self):
        self.actions.enter("leave_fuel")
        station = self.at_canister()
        self.assertEqual(routes()["canister.walk"]["points"][-1], [2240.91, -1783.65, 21.76])
        self.api.getbotposition.return_value = (2240.406, -1783.74, 21.756)
        self.api.getbottargetposition.return_value = PUMP
        self.actions.shop_dialog_shown("canister", *CANISTER_MENU.values(), api=self.api)
        self.actions.tick_dialog(self.api, "canister", CANISTER_MENU, station=station)
        self.api.SendDialogResponse.assert_not_called()
        self.api.getbotposition.return_value = (2240.912, -1783.646, 21.756)
        self.api.getbottargetposition.return_value = None
        for _ in range(2):
            self.actions.tick_dialog(self.api, "canister", CANISTER_MENU, station=station)
            self.actions.tick_pump(self.api, station, lambda: True)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=0, i="")
        self.api.SendPickup.assert_not_called()

    def test_dialog_stops_walk_at_reported_position_without_another_step_or_show(self):
        station = self.at_canister()
        self.actions.enter("canister")
        # PyRakBR has already stopped for this window, 1.725 m from the pickup.
        self.api.getbotposition.return_value = (2239.86, -1783.84, 21.76)
        self.actions.shop_dialog_shown("canister", *CANISTER_MENU.values(), api=self.api)
        for _ in range(3):
            self.actions.tick_dialog(self.api, "canister", CANISTER_MENU, station=station)
            self.actions.tick_pump(self.api, station, lambda: True)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=0, i="")
        self.api.SendPickup.assert_not_called()
        self.assertFalse(self.actions.pending_dialog(CANISTER_MENU))

    def test_early_canister_window_does_not_expand_pickup_or_trust_old_dialogs(self):
        station = self.at_canister()
        self.actions.enter("canister")
        self.api.getbotposition.return_value = (2239.86, -1783.84, 21.76)
        self.actions.tick_dialog(self.api, "canister", CANISTER_MENU, station=station)
        self.api.GetDialog.return_value = None
        with patch("time.monotonic", return_value=0) as now:
            self.actions.tick_pump(self.api, station, lambda: True)
            now.return_value = 1
            self.actions.tick_pump(self.api, station, lambda: True)
        self.api.SendPickup.assert_not_called()
        self.api.GetDialog.return_value = CANISTER_MENU
        self.api.getbotposition.return_value = (PUMP[0] - 2.01, *PUMP[1:])
        self.actions.shop_dialog_shown("canister", *CANISTER_MENU.values(), api=self.api)
        self.actions.tick_dialog(self.api, "canister", CANISTER_MENU, station=station)
        self.api.SendDialogResponse.assert_not_called()

    def test_same_id_is_not_permission_to_use_a_different_pickup(self):
        station = self.at_canister()
        self.actions.shop_dialog_shown("canister", *CANISTER_MENU.values(), api=self.api)
        for rows in ({}, {2048: pickup(1239)}, {2048: pickup(19132, SECOND_DOOR)},
                     {2048: pickup(position=(2241.9, -1783.5, 21.76))}, {65: pickup()},
                     {2048: pickup(), 66: pickup()}, {2048: dict(pickup(), spawn_type=1)}):
            with self.subTest(pickups=rows):
                self.api.getallpickups.return_value = rows
                self.actions.tick_dialog(self.api, "canister", CANISTER_MENU, station=station)
                self.api.SendDialogResponse.assert_not_called()

    def test_automatic_dialog_still_requires_call_task_fresh_event_and_current_window(self):
        station = self.at_canister()
        def tick(current=True):
            self.actions.tick_dialog(self.api, "canister", CANISTER_MENU, station=station,
                                     current=lambda: current)
        for rows in ({2048: pickup(1239)}, {2048: pickup(1650, SECOND_DOOR)}, {}):
            self.api.getallpickups.return_value = rows
            self.actions.shop_dialog_shown("canister", *CANISTER_MENU.values(), api=self.api)
            self.api.getallpickups.return_value = {2048: pickup()}
            tick()
        self.actions.shop_dialog_shown("canister", *CANISTER_MENU.values(), api=self.api)
        station = StationStop()
        station.answered(0)
        station.canister_task(5)
        tick()
        station.finished(6)
        tick(False)
        self.api.GetDialog.return_value = dict(CANISTER_MENU, dialog_id=999)
        tick()
        self.api.GetDialog.return_value = CANISTER_MENU
        self.actions.shop_dialog_shown("canister", 65535, 0, "", "", "", "", api=self.api)
        tick()
        self.api.SendDialogResponse.assert_not_called()

    def test_changed_pickup_restarts_settle_and_auto_dialog_suppresses_fallback(self):
        station = self.at_canister()
        self.actions.enter("canister")
        self.api.GetDialog.return_value = None
        self.api.getbotposition.return_value = PUMP
        with patch("time.monotonic", return_value=0) as now:
            self.actions.tick_pump(self.api, station, lambda: True)
            self.api.getallpickups.return_value = {84: pickup()}
            now.return_value = 1
            self.actions.tick_pump(self.api, station, lambda: True)
            self.api.GetDialog.return_value = CANISTER_MENU
            now.return_value = 2
            self.actions.tick_pump(self.api, station, lambda: True)
        self.api.SendPickup.assert_not_called()

    def test_window_replaced_while_checking_the_task_cannot_receive_yes(self):
        station = self.at_canister()
        self.actions.shop_dialog_shown("canister", *CANISTER_MENU.values(), api=self.api)

        def replaced():
            self.actions.shop_dialog_shown("canister", 9, 0, "Другое окно", "", "Да", "Нет", api=self.api)
            return True

        self.actions.tick_dialog(self.api, "canister", CANISTER_MENU, station=station, current=replaced)
        self.api.SendDialogResponse.assert_not_called()

    def test_shifted_second_door_requires_a_new_stop_and_rechecks_the_model(self):
        self.at_canister()
        self.api.GetDialog.return_value = None
        visit = ShopVisit("enter_shop")
        self.api.getbotposition.return_value = visit.door
        shifted = (SECOND_DOOR[0] + 1.3, *SECOND_DOOR[1:])
        door = {827: pickup(19132, shifted)}
        self.api.getallpickups.return_value = door

        def stand():
            visit.stand(self.api, stage="enter_shop", current=lambda: True)

        with patch("time.monotonic", return_value=0) as now:
            stand()
            now.return_value = 2
            stand()
            self.assertEqual(visit.door, shifted)
            self.assertIsNone(visit.arrived)
            self.api.getbotposition.return_value = shifted
            stand()
            now.return_value = 4
            self.api.getallpickups.side_effect = [door, {827: pickup(1239, shifted)}]
            stand()
            self.api.SendPickup.assert_not_called()
            self.api.getallpickups.side_effect = None
            stand()
        self.api.SendPickup.assert_called_once_with(827)

    def test_second_shop_uses_reassigned_pickup_after_automatic_transfer_grace(self):
        self.at_canister()
        visit = ShopVisit("enter_shop")
        self.api.GetDialog.return_value = None
        self.api.getbotposition.return_value = visit.door
        with patch("time.monotonic", return_value=0) as now:
            def stand():
                visit.stand(self.api, stage="enter_shop", current=lambda: True)
            stand()
            now.return_value = 1.3
            stand()
            self.api.SendPickup.assert_not_called()
            self.api.getallpickups.return_value = {2048: pickup(19132, SECOND_DOOR)}
            self.assertIsNone(canister_pickup(self.api))
            stand()
            stand()
        self.api.SendPickup.assert_called_once_with(2048)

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
        with patch("time.monotonic", return_value=15) as now:
            tick()
            now.return_value = 15.24
            tick()
            self.api.SendPickup.assert_not_called()
            now.return_value = 15.25
            tick()
            tick()
        self.api.SendPickup.assert_called_once_with(83)
        menu = dict(dialog_id=1, dialog_style=0, dialog_title="Покупка канистры",
                    dialog_info="Канистра на этой заправке стоит 500 руб Вы хотите купить ее?",
                    dialog_button1="Да", dialog_button2="Нет")
        self.api.GetDialog.return_value = menu
        self.actions.tick_dialog(self.api, "canister", menu, station=station)
        self.actions.shop_dialog_shown("canister", *menu.values(), api=self.api)
        self.api.getbotposition.return_value = (0, 0, 1)
        self.actions.tick_dialog(self.api, "canister", menu, station=station)
        self.api.SendDialogResponse.assert_not_called()
        self.api.getbotposition.return_value = PUMP
        self.actions.tick_dialog(self.api, "canister", menu, station=station)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=0, i="")
