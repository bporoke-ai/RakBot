"""Regression cases for the two RakSAMP 24/7 visits, with no network access."""
import unittest
from unittest.mock import Mock, call, patch

from story_actions import MedkitUse, StoryActions, dialog_choice, named_inventory_item
from story_drive import POINTS, SlavaDrive
from story_gps import GPSFeed
from story_guard import MILESTONES, StoryGuard
from story_interfaces import StoryMenus
from story_routes import routes
from story_shop import (FIRST_DOOR, MEDKIT_COUNTER, SHOP_EXIT, ShopVisit, at_cashier,
                        cashier_marker, shop_marker, shop_object, shop_parking)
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
        # A live parking icon can differ from the recorded stop.
        pin = (2306.45, -1918.27, 21.03)
        feed.set_checkpoint(pin)
        feed.set_icon(1, marker(pin))
        api = self.api
        api.getbotsyncstate.return_value = "vehicle"
        api.getbotinterior.return_value = 0
        api.getbotvehicle.return_value = {"vehicle_id": 9, "seat_id": 0}
        api.getbotposition.return_value = POINTS["first_shop"][-1]
        route = SlavaDrive()
        route.stage, route.key = "drive_shop", "first_shop"
        route.index = len(POINTS["first_shop"]) - 1
        route.goal = POINTS["first_shop"][-1]
        route.tick(api, "drive_shop", True, True, answered=True, parking=shop_marker(feed))
        self.assertEqual(api.MoveToCoord.call_args.args, pin)
        api.getbotposition.return_value = pin
        feed.set_icon(1, marker(FIRST_DOOR))
        self.assertEqual(shop_marker(feed), FIRST_DOOR)
        route.tick(api, "drive_shop", True, True, answered=True)
        self.assertEqual(route.finish, "exit")
        api.MoveToCoord.assert_called_once()
        feed.set_icon(1, None)
        self.assertIsNone(shop_marker(feed))

    def test_coexisting_icons_separate_driving_and_walking_targets(self):
        feed = GPSFeed()
        feed.enter("drive_shop")
        parking = (2313.3, -1920, 21.04)
        feed.set_icon(2, marker(FIRST_DOOR))
        feed.set_icon(3, marker(parking))
        self.assertEqual(shop_marker(feed), FIRST_DOOR)
        self.assertEqual(shop_parking(feed), parking)
        feed.set_icon(4, marker(POINTS["first_shop"][-1]))
        self.assertIsNone(shop_parking(feed))
        self.assertEqual(shop_marker(feed), FIRST_DOOR)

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
                car.exit(self.actions, self.api, parking=pin)
            self.api.setbotvehicle.assert_not_called()
            for now.return_value in (2, 4):
                car.exit(self.actions, self.api, parking=pin)
        self.api.setbotvehicle.assert_called_once_with(0)

    def test_no_extra_step_at_raksamp_threshold_without_a_marker(self):
        visit = ShopVisit("drive_shop")
        pos = visit.door
        self.assertEqual(pos, FIRST_DOOR)
        self.api.getbotposition.return_value = pos
        self.api.getbotinterior.return_value = 0
        with patch("time.monotonic", return_value=0) as now:
            visit.stand(self.api)
            now.return_value = 10.1
            visit.prepare(self.api, "drive_shop", pos)
            self.assertEqual(visit.door, FIRST_DOOR)
            self.assertEqual(visit.arrived, 0)
            self.assertFalse(visit.retried)
        self.api.MoveToCoord.assert_not_called()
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

    def test_only_the_first_counter_uses_buy_without_pickup_or_sign(self):
        for stage in ("medkit_buy", "medkit_buy", "repair_buy", "repair_buy"):
            self.actions.tick_shop(self.api, stage, [], MEDKIT_COUNTER, True)
        self.api.sendchat.assert_called_once_with("/buy")
        self.api.pickup_interact.assert_called_once_with(18)
        self.api.SendPickup.assert_not_called()

    def test_first_counter_immediately_uses_buy_even_with_live_pickup(self):
        self.api.getallpickups.return_value = {14: pickup(MEDKIT_COUNTER, 1314)}
        for _ in range(3):
            self.actions.tick_shop(self.api, "medkit_buy", [], MEDKIT_COUNTER, True)
            self.api.sendchat.assert_called_once_with("/buy")
        self.api.SendPickup.assert_not_called()

    def test_second_counter_uses_live_pickup_even_with_buy_sign(self):
        self.api.getallpickups.return_value = {14: pickup(MEDKIT_COUNTER, 1314)}
        labels = [dict(position=MEDKIT_COUNTER, text="Список товаров Введите /buy")]
        for _ in range(3):
            self.actions.tick_shop(self.api, "repair_buy", labels, MEDKIT_COUNTER, True)
            self.api.SendPickup.assert_called_once_with(14)
            self.api.sendchat.assert_not_called()
            self.api.pickup_interact.assert_not_called()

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

    def test_short_step_only_while_the_second_list_is_late(self):
        here = routes()["repair_buy.walk"]["points"][-1]
        self.api.getbotposition.return_value = here
        with patch("time.monotonic", return_value=0) as now:
            for now.return_value in (0, 1.13):
                self.actions.tick_shop(self.api, "repair_buy", [], here, True)
            self.api.MoveToCoord.assert_not_called()
            for now.return_value in (1.14, 2, 4):
                self.actions.tick_shop(self.api, "repair_buy", [], here, True)
            self.api.pickup_interact.assert_called_once_with(18)
            self.api.sendchat.assert_not_called()
            self.api.MoveToCoord.assert_called_once()
            self.assertEqual(list(self.api.MoveToCoord.call_args.args), routes()["exit_second_shop.walk"]["points"][0])
            self.assertTrue(self.api.MoveToCoord.call_args.kwargs["stop_on_dialog"])

    def test_repeated_timestamped_snapshot_cannot_block_exit_or_hide_a_new_menu(self):
        menu = dict(dialog("Ремонтный набор\t790 руб"), updated_at=10)
        with patch("time.monotonic", return_value=0) as now:
            self.show_shop(menu)
            now.return_value = 6
            self.actions.tick_dialog(self.api, "repair_buy", menu)
            self.api.SendDialogResponse.assert_called_once()
            repeat = dict(menu, updated_at=20)
            self.show_shop(repeat)
            self.actions.enter("exit_second_shop")
            self.assertFalse(self.actions.pending_dialog(repeat))
            self.assertTrue(self.actions.pending_dialog(dict(repeat, dialog_info="Другой товар")))

    def test_medkit_hint_survives_task_change_and_repeated_opens(self):
        self.ui.enter("medkit_buy")
        with patch("time.monotonic", return_value=0) as now:
            self.event(87, o=1, id=22)
            self.ui.enter("medkit_use")
            now.return_value = 1.19
            self.event(87, o=1, id=22)
            self.assertTrue(self.ui.shop_guide_pending)
            self.assertIsNone(self.ui.next_prompt(1))
            now.return_value = 1.2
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
        self.assertTrue(self.ui.personal_inventory)
        self.event(33, t=16)
        self.assertFalse(self.ui.inventory_open)
        self.assertIsNone(self.ui.inventory)

    def test_exit_discards_inventory_state_even_without_a_close_event(self):
        for opening in (dict(o=1, i=0, it=[22, 1, 7, 0, 0]), dict(o=1, i=1), dict(t=17)):
            with self.subTest(opening=opening):
                self.ui.enter("medkit_use")
                self.event(33, **opening)
                self.assertTrue(self.ui.inventory_open)
                self.ui.enter("exit_shop")
                self.assertFalse(self.ui.inventory_open)
                self.assertFalse(self.ui.personal_inventory)
                self.assertIsNone(self.ui.inventory)
                self.assertIsNone(self.ui.inventory_at)

    def test_partial_item_update_invalidates_slot_without_opening_a_trade(self):
        self.ui.enter("medkit_use")
        self.event(33, o=1, i=0, it=[22, 1, 7, 0, 0])
        self.event(33, t=19, i=22)
        self.assertIsNone(self.ui.inventory)
        self.assertIsNone(self.ui.inventory_at)
        self.assertTrue(self.ui.personal_inventory)
        self.ui.enter("exit_shop")
        self.event(33, t=19, i=1)
        self.assertFalse(self.ui.inventory_open)

    def test_recovery_starts_at_use_and_does_not_restart_on_exit_task(self):
        with patch("time.monotonic", return_value=100) as now:
            use = MedkitUse(7, 35)
            now.return_value = 102
            use.observe(self.api, "exit_shop", False)
            self.assertEqual(use.recovery_remaining(), 4.5)
            now.return_value = 106.5
            use.observe(self.api, "exit_shop", True)
            self.assertEqual(use.recovery_remaining(), 0)
            now.return_value = 110
            self.api.session.send_json.assert_not_called()
            self.assertEqual(use.recovery_remaining(), 0)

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

    def test_return_walk_only_after_successful_answer_even_if_goal_arrives_during_send(self):
        self.ui.enter("exit_shop")
        self.event(65, o=1, h="Дядя Слава", b="Ответить", t=2)
        prompt = self.ui.next_prompt(0)
        self.ui.start_prompt(prompt)
        self.assertIsNone(self.ui.walk_to_car_at)
        self.ui.enter("enter_style_car")
        self.ui.enter("drive_style")
        self.ui.failed_prompt(prompt, "Звонок отклонён")
        self.assertIsNone(self.ui.walk_to_car_at)
        self.assertIn("Звонок отклонён", self.ui.trip_wait())
        self.assertIsNone(self.ui.next_prompt(0))

    def test_post_shop_walk_timer_survives_early_caption_and_is_reset_after_trip(self):
        self.ui.enter("exit_shop")
        self.event(65, o=1, h="Дядя Слава", b="Ответить", t=2)
        prompt = self.ui.next_prompt(0)
        with patch("time.monotonic", return_value=308.395) as now:
            self.ui.start_prompt(prompt)
            self.ui.sent_prompt(prompt)
            self.ui.enter("enter_style_car")
            now.return_value = 309.09
            self.assertIn("ответил Славе", self.ui.trip_wait())
            now.return_value = 309.122
            self.assertIsNone(self.ui.trip_wait())
            self.ui.enter("drive_style")
            self.assertTrue(self.ui.return_call)
            self.ui.enter("drive_fuel")
            self.assertIsNone(self.ui.walk_to_car_at)
            self.assertFalse(self.ui.return_call)

    def show_shop(self, menu, stage="repair_buy"):
        self.api.GetDialog.return_value = menu
        self.actions.shop_dialog_shown(stage, menu["dialog_id"], menu["dialog_style"], menu["dialog_title"],
                                       menu["dialog_info"], menu["dialog_button1"], "", api=self.api)

    def test_reopened_second_shop_menu_can_be_identical(self):
        menu = dialog("1. Аптечка\t300 руб\n2. Ремонтный набор\t790 руб", 4)
        self.api.GetDialog.return_value = menu
        self.actions.tick_dialog(self.api, "medkit_buy", menu)
        self.actions.enter("repair_buy")
        self.assertFalse(self.actions.pending_dialog(menu))
        self.actions.tick_shop(self.api, "repair_buy", [
            {"text": "Список товаров Введите /buy", "position": MEDKIT_COUNTER}], MEDKIT_COUNTER, True)
        self.api.pickup_interact.assert_called_once_with(18)
        self.api.sendchat.assert_not_called()
        self.assertFalse(self.actions.pending_dialog(menu))
        with patch("time.monotonic", return_value=0) as now:
            self.show_shop(menu)
            for now.return_value in (0, 4.99, 5, 5.62):
                self.show_shop(menu)
                self.actions.tick_dialog(self.api, "repair_buy", menu)
                self.api.SendDialogResponse.assert_called_once_with(r=1, l=0)
            self.assertIn("строка 2", self.actions.status)
            for now.return_value in (5.63, 10, 20):
                self.show_shop(menu)
                self.actions.tick_dialog(self.api, "repair_buy", menu)
        self.assertEqual(self.api.SendDialogResponse.call_args_list, [call(r=1, l=0), call(r=1, l=1)])

    def test_early_list_waits_for_repair_task_and_uses_original_opening_time(self):
        menu = dialog("Ремонтный набор\t790 руб")
        with patch("time.monotonic", return_value=0) as now:
            self.show_shop(menu, "enter_shop")
            now.return_value = 5
            self.actions.tick_dialog(self.api, "enter_shop", menu)
            self.api.SendDialogResponse.assert_not_called()
            self.actions.tick_shop(self.api, "repair_buy", [], MEDKIT_COUNTER, True)
            self.api.sendchat.assert_not_called()
            now.return_value = 5.63
            self.actions.tick_dialog(self.api, "repair_buy", menu)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=0)

    def test_early_list_outside_or_away_from_cashier_is_not_a_purchase(self):
        menu = dialog("Ремонтный набор")
        with patch("time.monotonic", return_value=0) as now:
            for interior, position in [(0, MEDKIT_COUNTER), (1, SHOP_EXIT)]:
                self.api.getbotinterior.return_value = interior
                self.api.getbotposition.return_value = position
                self.show_shop(menu, "enter_shop")
                now.return_value += 6
                self.api.getbotinterior.return_value = 1
                self.api.getbotposition.return_value = MEDKIT_COUNTER
                self.actions.tick_dialog(self.api, "repair_buy", menu)
        self.api.SendDialogResponse.assert_not_called()

    def test_new_list_after_close_or_replacement_gets_its_own_delay(self):
        menu = dialog("Ремонтный набор\t790 руб")
        with patch("time.monotonic", return_value=0) as now:
            self.show_shop(menu)
            now.return_value = 5
            self.actions.shop_dialog_closed()
            now.return_value = 6
            self.actions.tick_dialog(self.api, "repair_buy", menu)
            self.show_shop(menu)
            self.actions.tick_dialog(self.api, "repair_buy", menu)
            now.return_value = 10
            replacement = dialog("Аптечка\t300 руб\nРемонтный набор\t790 руб")
            self.show_shop(replacement)
            now.return_value = 15.62
            self.actions.tick_dialog(self.api, "repair_buy", replacement)
            self.api.SendDialogResponse.assert_not_called()
            now.return_value = 15.63
            self.actions.tick_dialog(self.api, "repair_buy", replacement)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=1)

    def test_repair_rechecks_shop_menu_task_and_manual_control(self):
        menu = dialog("Ремонтный набор\t790 руб")
        with patch("time.monotonic", return_value=0) as now:
            self.show_shop(menu)
            now.return_value = 6
            self.api.getbotposition.return_value = SHOP_EXIT
            self.actions.tick_dialog(self.api, "repair_buy", menu)
            self.api.getbotposition.return_value = MEDKIT_COUNTER
            self.api.getbotinterior.return_value = 0
            self.actions.tick_dialog(self.api, "repair_buy", menu)
            self.api.getbotinterior.return_value = 1
            self.api.GetDialog.return_value = dict(menu, dialog_id=3)
            self.actions.tick_dialog(self.api, "repair_buy", menu)
            self.api.GetDialog.return_value = menu
            self.actions.tick_dialog(self.api, "repair_buy", menu, current=lambda: False)
            self.actions.answered_dialog = dict(menu)
            self.actions.tick_dialog(self.api, "repair_buy", menu)
        self.api.SendDialogResponse.assert_not_called()

    def test_repair_close_during_last_check_cancels_purchase(self):
        menu = dialog("Ремонтный набор\t790 руб")
        with patch("time.monotonic", return_value=0) as now:
            self.show_shop(menu)
            now.return_value = 6
            def close():
                self.actions.shop_dialog_closed()
                return True
            self.actions.tick_dialog(self.api, "repair_buy", menu, current=close)
        self.api.SendDialogResponse.assert_not_called()

    def test_rejected_repair_purchase_never_retries(self):
        menu = dialog("Ремонтный набор\t790 руб")
        self.api.SendDialogResponse.return_value = False
        with patch("time.monotonic", return_value=0) as now:
            self.show_shop(menu)
            for now.return_value in (6, 12, 24):
                self.actions.tick_dialog(self.api, "repair_buy", menu)
                self.show_shop(menu)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=0)

    def test_second_hint_waits_after_sending_even_with_an_early_close(self):
        self.ui.enter("repair_buy")
        with patch("time.monotonic", return_value=0) as now:
            self.event(87, o=1, id=24)
            self.ui.enter("exit_second_shop")
            now.return_value = 2.63
            self.assertIsNone(self.ui.next_prompt(1))
            now.return_value = 2.64
            guide = self.ui.next_prompt(1)
            self.ui.start_prompt(guide)
            guide.send(self.api)
            self.ui.sent_prompt(guide)
            self.event(87, c=1, id=2)
            self.assertTrue(self.ui.shop_guide_pending)
            self.assertIsNone(self.ui.next_prompt(1))
            self.event(87, c=1)
            self.assertFalse(self.ui.shop_guide_pending)
            self.assertIsNotNone(self.ui.trip_wait())
            now.return_value = 3.24
            self.assertIsNone(self.ui.trip_wait())

    def test_repair_hint_without_echo_releases_the_counter_after_one_successful_close(self):
        self.ui.enter("repair_buy")
        with patch("time.monotonic", return_value=0) as now:
            self.event(87, o=1, id=24)
            now.return_value = 2.64
            guide = self.ui.next_prompt(1)
            self.ui.start_prompt(guide)
            self.assertTrue(guide.send(self.api))
            self.ui.sent_prompt(guide)
            self.event(87, o=1, id=24)
            now.return_value = 3.22
            self.assertTrue(self.ui.shop_guide_pending)
            now.return_value = 3.24
            self.assertFalse(self.ui.shop_guide_pending)
            self.assertEqual(self.ui.stage, "repair_buy")
            self.assertIsNone(self.ui.next_prompt(1))
            self.ui.enter("exit_second_shop")
            self.assertFalse(self.ui.shop_guide_pending)
            self.assertIsNone(self.ui.trip_wait())
            self.api.session.send_json.assert_called_once_with(87, {"c": 1}, packet_name="interface_tutorial_hint_close")

    def test_failed_repair_hint_keeps_exit_blocked_after_task_change(self):
        self.ui.enter("repair_buy")
        with patch("time.monotonic", return_value=0) as now:
            self.event(87, o=1, id=24)
            now.return_value = 3
            guide = self.ui.next_prompt(1)
            self.ui.start_prompt(guide)
            self.ui.failed_prompt(guide, "Ошибка")
            self.ui.enter("exit_second_shop")
            now.return_value = 10
            self.assertIn("Ошибка", self.ui.trip_wait())
            self.assertIsNone(self.ui.next_prompt(1))

    def test_replacing_repair_hint_cancels_the_scheduled_close(self):
        self.ui.enter("repair_buy")
        with patch("time.monotonic", return_value=0) as now:
            self.event(87, o=1, id=24)
            self.event(87, o=1, id=2)
            current = self.ui.next_prompt(1)
            self.assertEqual(current.values, ("2", 0))
            self.ui.start_prompt(current)
            self.assertTrue(current.send(self.api))
            self.ui.sent_prompt(current)
            now.return_value = 5
            self.assertIsNone(self.ui.next_prompt(1))
            self.assertFalse(self.ui.shop_guide_pending)
            self.api.session.send_json.assert_called_once_with(87, {"c": 1}, packet_name="interface_tutorial_guide_close")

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

    def test_full_snapshot_repeats_but_does_not_restart_the_use_timer(self):
        rows = [58, 1, 11, None, 0, 22, 2, 0, "meta", None]
        self.ui.enter("medkit_use")
        with patch("time.monotonic", return_value=0) as now:
            self.event(33, o=1, i=0, it=rows)
            for now.return_value in (.1, .3, 1, 1.79, 1.8, 2, 10):
                self.event(33, o=1, i=0, it=list(rows))
                self.actions.tick_inventory(self.api, self.ui.stage, self.ui.inventory,
                                            self.ui.inventory_open, received_at=self.ui.inventory_at)
                self.assertEqual(self.api.session.send_json.call_count, int(now.return_value >= 1.8))
        self.api.session.send_json.assert_called_once_with(
            33, {"ga": 22, "s": 0, "os": 0, "t": 19}, packet_name="interface_medkit_use")

    def test_trade_close_and_partial_update_invalidate_the_hold(self):
        self.ui.enter("medkit_use")
        for event in (dict(c=1), dict(t=23), dict(o=1, i=1, it=[22, 1, 9, 0, 0]), dict(t=17)):
            with self.subTest(event=event), patch("time.monotonic", return_value=0) as now:
                self.event(33, o=1, i=0, it=[22, 1, 7, 0, 0])
                self.actions.tick_inventory(self.api, self.ui.stage, self.ui.inventory, self.ui.inventory_open)
                self.event(33, **event)
                self.assertIsNone(self.ui.inventory)
                now.return_value = 4
                self.actions.tick_inventory(self.api, self.ui.stage, self.ui.inventory, self.ui.inventory_open)
                self.assertIsNone(self.actions.medkit_press)
                self.api.session.send_json.assert_not_called()

    def test_three_lines_even_if_next_one_arrives_inside_send(self):
        self.ui.enter("exit_shop")
        self.event(65, o=1, h="Дядя Слава", t=6, b="Ответить")
        lines = ["Алло! Ну что там, жить будешь?", "Слушай, раз уж я тебе свою машину дал,",
                 "Сгоняй в сервис и освежи ей краску."]
        def next_line(*args, **kwargs):
            if lines:
                self.event(114, o=1, t="Дядя Слава: " + lines.pop(0), d=2)
            return True
        self.api.session.send_json.side_effect = next_line
        with patch("time.monotonic") as now:
            for now.return_value in (0, 2, 4, 6):
                if now.return_value == 2:
                    self.ui.enter("enter_style_car")
                if now.return_value == 4:
                    self.ui.enter("drive_style")
                prompt = self.ui.next_prompt(0)
                self.assertIsNotNone(prompt)
                self.ui.start_prompt(prompt)
                self.assertTrue(prompt.send(self.api))
                self.ui.sent_prompt(prompt)
                self.assertIsNone(self.ui.next_prompt(0))
            self.assertEqual(self.ui.line_counts["exit_shop"], 3)
            self.assertFalse(self.ui.return_call)
        self.assertEqual(self.api.session.send_json.call_args_list, [
            call(65, {"b": 1, "t": 6}, packet_name="interface_call_notification_response"),
            *[call(114, {"c": 1}, packet_name="interface_npc_dialog_response")] * 3])

    def test_drive_call_gate_and_restore_only_after_line(self):
        self.ui.enter("drive_shop")
        self.assertIsNone(self.ui.trip_wait())
        self.ui.shop_quest(False)
        self.ui.shop_destination(FIRST_DOOR)
        self.assertIn("звонка", self.ui.trip_wait())
        self.event(65, o=1, h="Дядя Слава", t=6, b="Ответить")
        prompt = self.ui.next_prompt(0)
        self.ui.start_prompt(prompt)
        self.ui.sent_prompt(prompt)
        with patch("time.monotonic", return_value=0) as now:
            self.event(114, o=1, t="Дядя Слава: Алло! Аккуратней там за рулем. Чтоб ни царапины.", d=5)
            self.assertIsNone(self.ui.trip_wait())
            now.return_value = 5
            self.ui.start_prompt(self.ui.next_prompt(0))
            self.assertIn("возвращения", self.ui.trip_wait())
            self.ui.shop_quest(True)
            self.assertIsNone(self.ui.trip_wait())
            self.ui.shop_quest(False)
            self.assertIsNone(self.ui.trip_wait())

    def test_replaced_car_must_be_alone_and_match_the_parking_space(self):
        car = StoryTransport()
        car.parked = car.car = (9, 1)
        pos = car.parked_at = (2307, -1918, 21)
        vehicle = dict(vehicle_id=17, model_id=1, x=2307, y=-1918, z=21)
        for fleet in ({}, {17: dict(vehicle, x=2320)}, {17: dict(vehicle, model_id=2)},
                      {17: vehicle, 15: dict(vehicle, vehicle_id=15)}):
            self.api.getallvehicles.return_value = fleet
            self.assertIsNone(car._candidate(self.api, self.actions, "drive_style", pos, None, {}))
        self.api.getallvehicles.return_value = {17: vehicle}
        self.assertEqual(car._candidate(self.api, self.actions, "drive_style", pos, None, {}), (17, 1, pos))

    def test_only_one_nearby_garage_pin_updates_the_route(self):
        from story_styling import GARAGE, garage_marker
        last = POINTS["styling"][-1]
        goal = (GARAGE[0] + 2, *GARAGE[1:])
        self.assertIsNone(garage_marker({1: goal, 2: GARAGE}))
        self.api.getbotposition.return_value = last
        self.api.getbotinterior.return_value = 0
        self.api.getbotsyncstate.return_value = "vehicle"
        self.api.getbotvehicle.return_value = dict(vehicle_id=17, seat_id=0)
        route = SlavaDrive()
        route.stage, route.key = "drive_style", "styling"
        route.index, route.goal = len(POINTS["styling"]) - 1, last
        route.tick(self.api, "drive_style", True, True, parking=garage_marker({1: goal, 2: FIRST_DOOR}))
        self.assertEqual(self.api.MoveToCoord.call_args.args, goal)
