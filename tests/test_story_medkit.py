"""Regression cases for the two RakSAMP 24/7 visits, with no network access."""
import unittest
from unittest.mock import Mock, call, patch

from story_actions import MedkitUse, StoryActions, dialog_choice, named_inventory_item
from story_gps import GPSFeed
from story_guard import MILESTONES, StoryGuard
from story_interfaces import StoryMenus
from story_routes import RecordedRoute, routes
from story_shop import (FIRST_DOOR, MEDKIT_COUNTER, SHOP_EXIT, ShopVisit, at_cashier,
                        cashier_marker, shop_marker, shop_object)
from story_transport import StoryTransport


class Interfaces:
    INVENTORY, CASES, REWARD, SHOP_FOOD = 33, 73, 74, 3
    CALL_NOTIFICATION, NOTIFICATION, DIALOG_NPC = 65, 13, 114


def pickup(xyz, model=19132):
    return dict(model_id=model, spawn_type=23, **dict(zip("xyz", xyz)))


def marker(xyz):
    return dict(type=85, style=0, position=xyz)


def dialog(rows, style=2):
    return dict(dialog_id=5, dialog_style=style, dialog_title="Магазин 24/7",
                dialog_button1="Купить", dialog_info=rows)


class Visit(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.session.connected = self.api.session.sync.enabled = True
        self.api.session.players.bot.frozen = False
        self.api.session.send_json.return_value = True
        self.api.getbotinterior.return_value = 1
        self.api.getbotposition.return_value = MEDKIT_COUNTER
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getbottargetposition.return_value = None
        self.api.MoveToCoord.return_value = 1
        self.api.GetDialog.return_value = None
        self.api.getallpickups.return_value = {}
        self.actions = StoryActions()
        self.ui = StoryMenus()

    def event(self, iid, **values):
        self.ui.receive(iid, values, Interfaces)

    def test_both_entry_captions_are_stage_scoped(self):
        guard = StoryGuard()
        for row in MILESTONES[:5]:
            guard.observe(row["task"])
        guard.observe("Завести мотор")
        self.assertEqual(guard.snapshot()["stage_id"], "start_engine")
        for title in ("Отправьтесь в магазин «24/7»", "Войдите в магазин 24/7"):
            guard.observe(title)
            self.assertTrue(guard.allowed)
            self.assertEqual(guard.snapshot()["stage_id"], "drive_shop")
        for row in MILESTONES[6:14]:
            guard.observe(row["task"])
        guard.observe("Войдите в магазин 24/7")
        self.assertEqual(guard.snapshot()["stage_id"], "enter_shop")

    def test_park_near_current_icon_then_accept_door_even_if_checkpoint_lingers(self):
        feed = GPSFeed()
        feed.enter("drive_shop")
        pin = (2307.31, -1918.29, 21.04)
        feed.set_checkpoint(pin)
        feed.set_icon(1, marker(pin))
        api = self.api
        api.getbotsyncstate.return_value = "vehicle"
        api.getbotinterior.return_value = 0
        api.getbotvehicle.return_value = {"vehicle_id": 9, "seat_id": 0}
        api.getbotposition.return_value = routes()["drive_shop.vehicle"]["points"][-1]
        route = RecordedRoute()
        route.tick(api, "drive_shop", True, (9, 1), parking_target=shop_marker(feed))
        self.assertEqual(api.MoveToCoord.call_args.args, pin)
        api.getbotposition.return_value = pin
        feed.set_icon(1, marker(FIRST_DOOR))
        self.assertEqual(shop_marker(feed), FIRST_DOOR)
        route.tick(api, "drive_shop", True, (9, 1))
        self.assertEqual(route.finish, "exit")
        api.MoveToCoord.assert_called_once()
        feed.set_icon(1, None)
        self.assertIsNone(shop_marker(feed))

    def test_stable_parking_pin_does_not_hold_the_car_forever(self):
        pin = (2307.31, -1918.29, 21.04)
        self.actions.enter("drive_shop")
        car = StoryTransport()
        car.car = (9, 1)
        self.api.getbotvehicle.return_value = {"vehicle_id": 9, "seat_id": 0}
        self.api.getbotposition.return_value = pin
        self.api.getbotsyncstate.return_value = "vehicle"
        self.api.getbotinterior.return_value = 0
        with patch("time.monotonic") as now:
            for now.return_value in (0, 1.99):
                car.exit_at_shop(self.actions, self.api, pin)
            self.api.setbotvehicle.assert_not_called()
            for now.return_value in (2, 4):
                car.exit_at_shop(self.actions, self.api, pin)
        self.api.setbotvehicle.assert_called_once_with(0)

    def test_last_step_to_raksamp_threshold_only_when_no_marker_ever_appeared(self):
        visit = ShopVisit("drive_shop")
        pos = visit.door
        self.api.getbotposition.return_value = pos
        self.api.getbotinterior.return_value = 0
        with patch("time.monotonic", return_value=0) as now:
            visit.stand(self.api)
            now.return_value = 10.1
            visit.prepare(self.api, "drive_shop", pos)
            self.assertEqual(visit.door, FIRST_DOOR)
            self.assertIsNone(visit.arrived)
        self.api.SendPickup.assert_not_called()

    def test_only_an_unambiguous_live_counter_changes_the_walk(self):
        changed = (1548.25, 414.42, 1001.04)
        icons = {1: marker(changed), 2: marker(SHOP_EXIT)}
        self.assertEqual(cashier_marker(icons), changed)
        self.assertEqual(cashier_marker({**icons, 3: marker(MEDKIT_COUNTER)}), MEDKIT_COUNTER)
        self.api.getbotposition.return_value = SHOP_EXIT
        self.actions.tick_shop(self.api, "medkit_buy", [], SHOP_EXIT, True, icons=icons)
        self.assertEqual(self.api.MoveToCoord.call_args.args, changed)
        self.api.sendchat.assert_not_called()
        self.assertFalse(at_cashier(self.api))
        self.api.getbotposition.return_value = changed
        self.assertTrue(at_cashier(self.api))
        self.api.getbotinterior.return_value = 0
        self.assertFalse(at_cashier(self.api))

    def test_no_pickup_or_sign_uses_buy_only_at_first_counter(self):
        for stage in ("medkit_buy", "medkit_buy", "repair_buy"):
            self.actions.tick_shop(self.api, stage, [], MEDKIT_COUNTER, True)
        self.api.sendchat.assert_called_once_with("/buy")
        self.api.SendPickup.assert_not_called()

    def test_ignored_counter_pickup_falls_back_to_buy_exactly_once(self):
        self.api.getallpickups.return_value = {14: pickup(MEDKIT_COUNTER, 1314)}
        with patch("time.monotonic") as now:
            for now.return_value in (0, 1.9):
                self.actions.tick_shop(self.api, "medkit_buy", [], MEDKIT_COUNTER, True)
            self.api.sendchat.assert_not_called()
            for now.return_value in (2.0, 5.1):
                self.actions.tick_shop(self.api, "medkit_buy", [], MEDKIT_COUNTER, True)
        self.api.SendPickup.assert_called_once_with(14)
        self.api.sendchat.assert_called_once_with("/buy")

    def test_name_only_price_and_duplicate_rows(self):
        msg = dialog("1. Телефон\n2. {FF0000}Аптечка")
        self.api.GetDialog.return_value = msg
        for _ in range(3):
            self.actions.tick_dialog(self.api, "medkit_buy", msg)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=1)
        for body in ("Аптечка\nАптечка", "Аптечка\nАптечка 300 руб", "Аптечка\t300 BC", "Аптечка 301 руб"):
            self.assertIsNone(dialog_choice("medkit_buy", dialog(body)), body)
        self.assertEqual(dialog_choice("repair_buy", dialog("Товары\nАптечка\nРемонтный набор", 5)),
                         dict(r=1, l=1))

    def test_medkit_hint_survives_task_change_and_repeated_opens(self):
        self.ui.enter("medkit_buy")
        with patch("time.monotonic", return_value=0) as now:
            self.event(87, o=1, id=22)
            self.ui.enter("medkit_use")
            now.return_value = 2.8
            self.event(87, o=1, id=22)
            self.assertTrue(self.ui.shop_guide_pending)
            self.assertIsNone(self.ui.next_prompt(1))
            now.return_value = 3
            prompt = self.ui.next_prompt(1)
            self.ui.start_prompt(prompt)
            prompt.send(self.api)
            self.ui.sent_prompt(prompt)
            self.assertIsNone(self.ui.next_prompt(1))
            self.assertFalse(self.ui.shop_guide_pending)
        self.api.session.send_json.assert_called_once_with(87, {"c": 1}, packet_name="interface_medkit_hint_close")

    def test_replaced_and_closed_guide_does_not_get_a_late_click(self):
        self.ui.enter("medkit_buy")
        with patch("time.monotonic", return_value=0) as now:
            self.event(87, o=1, id=22)
            self.event(87, o=1, id=24)
            now.return_value = 10
            self.assertIsNone(self.ui.next_prompt())
            self.event(87, o=1, id=22)
            self.event(87, c=1)
            now.return_value = 20
            self.assertIsNone(self.ui.next_prompt())

    def test_only_a_current_personal_inventory_is_carried_into_use(self):
        self.ui.enter("medkit_buy")
        rows = [58, 1, 0, 0, 0, 22, 1, 6, 0, 0]
        self.event(33, o=1, i=0, it=rows)
        self.ui.enter("medkit_use")
        self.assertEqual(named_inventory_item(self.ui.inventory, "аптечка", None), (22, 6))
        self.assertIsNone(named_inventory_item([22, 1, 256, 0, 0], "аптечка", None))
        self.event(33, o=1, i=1, it=rows)
        self.assertIsNone(self.ui.inventory)
        self.assertFalse(self.ui.personal_inventory)
        self.event(33, o=1, i=0, it=rows)
        self.ui.enter("exit_shop")
        self.assertTrue(self.ui.personal_inventory)
        self.event(33, t=16)
        self.assertFalse(self.ui.inventory_open)
        self.assertIsNone(self.ui.inventory)

    def test_inventory_close_rejection_never_reuses_item(self):
        medkit = MedkitUse(7, 35)
        self.api.session.send_json.return_value = False
        medkit.close_inventory(self.api)
        medkit.close_inventory(self.api)
        self.api.session.send_json.assert_called_once_with(33, {"t": 16}, packet_name="interface_inventory_close")
        self.assertTrue(medkit.close_error)
        self.api.inventory_action.assert_not_called()

    def test_exit_rechecks_id_and_caps_attempts(self):
        door = (1545.22, 416.33, 1001.04)
        self.api.getbotposition.return_value = door
        with patch("time.monotonic") as now:
            for now.return_value, key in ((0, 733), (1.1, 733), (1.2, 996), (10, 996)):
                self.api.getallpickups.return_value = {key: pickup(door)}
                self.actions.tick_shop_exit(self.api, "exit_shop")
        self.assertEqual(self.api.SendPickup.call_args_list, [call(733), call(996)])
        self.api.getallpickups.return_value = {733: pickup(door), 996: pickup(door)}
        self.assertIsNone(shop_object(self.api, leaving=True))

    def test_exit_cannot_activate_a_replaced_pickup_during_sync(self):
        self.api.getbotposition.return_value = SHOP_EXIT
        self.api.getallpickups.side_effect = [{733: pickup(SHOP_EXIT)}, {996: pickup(SHOP_EXIT)}]
        self.actions.tick_shop_exit(self.api, "exit_shop")
        self.api.SendPickup.assert_not_called()

    def test_shop_call_releases_on_new_destination_even_during_send(self):
        self.ui.enter("drive_shop")
        self.event(65, o=1, h="Дядя Слава", b="Ответить", t=3)
        prompt = self.ui.next_prompt(0)
        self.ui.start_prompt(prompt)
        self.assertTrue(self.ui.shop_call_wait)
        self.ui.shop_destination([0, 0, 0])
        self.assertTrue(self.ui.shop_call_wait)
        self.ui.shop_destination(FIRST_DOOR)
        self.ui.sent_prompt(prompt)
        self.assertFalse(self.ui.shop_call_wait)

    def test_outgoing_call_after_shop_waits_for_outside_and_survives_boarding_caption(self):
        self.ui.enter("exit_shop")
        self.event(65, o=1, h="Дядя Слава", b="Ответить", t=2)
        self.assertIsNone(self.ui.next_prompt(1))
        prompt = self.ui.next_prompt(0)
        self.ui.start_prompt(prompt)
        self.ui.sent_prompt(prompt)
        with patch("time.monotonic", return_value=1) as now:
            self.event(114, o=1, d=5, t="Дядя Слава: Алло! Ну что там, жить будешь?")
            self.ui.enter("enter_style_car")
            self.assertIsNone(self.ui.next_prompt(0))
            now.return_value = 6.1
            self.assertEqual(self.ui.next_prompt(0).kind, "line")

    def test_reopened_second_shop_menu_can_be_identical(self):
        menu = dialog("1. Аптечка\t300 руб\n2. Ремонтный набор\t790 руб", 4)
        self.api.GetDialog.return_value = menu
        self.actions.tick_dialog(self.api, "medkit_buy", menu)
        self.actions.enter("repair_buy")
        self.assertFalse(self.actions.pending_dialog(menu))
        self.actions.tick_shop(self.api, "repair_buy", [
            {"text": "Список товаров Введите /buy", "position": MEDKIT_COUNTER}], MEDKIT_COUNTER, True)
        self.api.sendchat.assert_called_once_with("/buy")
        self.assertFalse(self.actions.pending_dialog(menu))
        for _ in range(2):
            self.actions.shop_dialog_shown("repair_buy", 5, 4, "Магазин 24/7", menu["dialog_info"], "Купить", "")
            self.actions.tick_dialog(self.api, "repair_buy", menu)
        self.assertEqual(self.api.SendDialogResponse.call_args_list, [call(r=1, l=0), call(r=1, l=1)])

    def test_second_hint_waits_for_matching_close(self):
        self.ui.enter("repair_buy")
        with patch("time.monotonic", return_value=0) as now:
            self.event(87, o=1, id=24)
            self.ui.enter("exit_second_shop")
            now.return_value = 2.9
            self.assertIsNone(self.ui.next_prompt(1))
            now.return_value = 3
            guide = self.ui.next_prompt(1)
            self.ui.start_prompt(guide)
            guide.send(self.api)
            self.ui.sent_prompt(guide)
            self.event(87, c=1, id=2)
            self.assertTrue(self.ui.shop_guide_pending)
            self.assertIsNone(self.ui.next_prompt(1))
            self.event(87, c=1)
            self.assertFalse(self.ui.shop_guide_pending)

    def test_second_entry_only_once_for_a_unique_authorized_pickup(self):
        visit = ShopVisit("enter_shop")
        self.api.getbotinterior.return_value = 0
        self.api.getbotposition.return_value = visit.door
        row = pickup(visit.door)
        with patch("time.monotonic", return_value=0) as now:
            visit.stand(self.api, stage="enter_shop", current=lambda: True)
            now.return_value = 2
            self.api.getallpickups.return_value = {83: row, 96: row}
            visit.stand(self.api, stage="enter_shop", current=lambda: True)
            self.api.getallpickups.return_value = {96: row}
            visit.stand(self.api, stage="enter_shop", current=lambda: False)
            visit.stand(self.api, stage="repair_buy", current=lambda: True)
            self.api.SendPickup.assert_not_called()
            for _ in range(3):
                visit.stand(self.api, stage="enter_shop", current=lambda: True)
        self.api.SendPickup.assert_called_once_with(96)

    def test_progress_response_is_delayed_and_uses_only_the_live_button(self):
        self.ui.enter("drive_shop")
        with patch("time.monotonic", return_value=3) as now:
            self.event(13, o=1, i="Прогресс сохранён", t=3, s=-1, b=77)
            self.ui.enter("medkit_buy")
            now.return_value = 4.8
            self.assertIsNone(self.ui.next_prompt(1))
            now.return_value = 5
            reply = self.ui.next_prompt(1)
            self.ui.start_prompt(reply)
            reply.send(self.api)
            self.assertIsNone(self.ui.next_prompt(1))
        self.api.session.send_json.assert_called_once_with(13, {"b": 77, "s": -1, "t": 1},
                                                          packet_name="interface_notification_response")
