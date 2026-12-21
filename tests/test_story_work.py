import unittest
from unittest.mock import Mock, patch

from story_actions import StoryActions
from story_reference_routes import tracks
from story_routes import routes
from story_work import TutorialWork


def endpoint(key):
    return tracks()[key]["points"][-1]


def dialog(title, text, first="Да", second="Нет"):
    return dict(dialog_id=6, dialog_style=0, dialog_title=title, dialog_info=text,
                dialog_button1=first, dialog_button2=second)


class StationTests(unittest.TestCase):
    def setUp(self):
        self.work = TutorialWork()
        self.actions = StoryActions()
        self.api = Mock()
        self.api.is_connected.return_value = True
        self.api.getbotinterior.return_value = 0
        self.api.getbotsyncstate.return_value = "vehicle"
        self.api.getbottargetposition.return_value = None
        self.api.getbotposition.return_value = routes()["drive_fuel.vehicle"]["points"][-1]
        self.api.getbotmoney.return_value = 125
        self.offer = dict(o=1, m=112, ma=[25]*5, r=1, v=1,
                          h="Рекомендуемый тип топлива: [color=#ffc700]95[/color]")

    def tick(self):
        return self.work.fuel_tick(self.api, self.actions, current=lambda: True)

    def test_offer_before_task_one_order_and_separate_receipt(self):
        self.work.enter("drive_fuel")
        self.work.ui(2, self.offer)
        self.tick()
        self.api.session.send_json.assert_not_called()
        self.work.enter("refuel")
        self.assertTrue(self.work.native_fuel)
        self.tick()
        self.work.ui(2, self.offer)
        self.tick()
        self.api.session.send_json.assert_called_once_with(
            2, dict(f=1, t=0, v=5), packet_name="interface_tutorial_fuel")
        self.assertTrue(self.actions.fuel_requested)
        self.assertEqual(self.work.report, dict(recommended_octane=95, fuel_requested_liters=5))
        self.work.enter("leave_fuel")
        line = "~w~Сумма: ~g~~h~0 rub~n~~w~Литров: ~b~107"
        self.work.game_text(line.encode("utf8").decode("cp1251"))
        self.assertEqual(self.work.report["fuel_cost"], 0)
        self.assertEqual(self.work.report["fuel_liters"], 107)
        self.assertTrue(self.work.report["fuel_next_task"])

    def test_price_currency_grade_and_volume_constraints(self):
        self.work.enter("refuel")
        for bad in (dict(ma=[1, 26, 3, 4, 5]), dict(ma=[25]*4), dict(r=2), dict(m=0),
                    dict(v=0), dict(h="Рекомендуемый тип топлива: 98"), dict(r=True),
                    dict(currency="BC"), dict(premium=True), dict(total=120), dict(c=1)):
            self.work.ui(2, dict(self.offer, **bad))
            self.tick()
        self.api.session.send_json.assert_not_called()
        self.work.ui(2, dict(self.offer, m=3))
        self.tick()
        self.assertEqual(self.api.session.send_json.call_args.args[1]["v"], 2)

    def test_no_dispatch_after_expiry_close_or_inadequate_budget(self):
        self.work.enter("refuel")
        with patch("time.monotonic", return_value=1) as clock:
            self.work.ui(2, self.offer)
            clock.return_value = 12
            self.tick()
        self.work.ui(2, self.offer)
        self.actions.config["fuel_max_cost"] = 124
        self.tick()
        self.actions.config["fuel_max_cost"] = 125
        self.api.getbotmoney.return_value = 124
        self.tick()
        self.api.getbotmoney.return_value = 125
        self.api.getbotposition.return_value = endpoint("pull_out")
        self.tick()
        self.api.getbotposition.return_value = endpoint("fuel")
        self.api.getbotmoney.side_effect = lambda: self.work.ui(2, {"c": 1}) or 125
        self.tick()
        self.assertFalse(self.work.native_fuel)
        self.api.session.send_json.assert_not_called()

    def test_failed_order_blocks_both_fuel_adapters(self):
        self.work.enter("refuel")
        self.work.ui(2, self.offer)
        self.api.session.send_json.return_value = False
        self.tick()
        self.tick()
        self.api.session.send_json.assert_called_once()
        self.assertNotIn("fuel_requested_liters", self.work.report)
        quote = dict(recommended="АИ-95", liters=5, unit_price=25, total=125, currency="RUB_GAME")
        self.actions.tick_fuel(self.api, "refuel", quote, True)
        self.api.pay_story_fuel.assert_not_called()


class PickupTests(unittest.TestCase):
    def setUp(self):
        self.work = TutorialWork()
        self.api = Mock()
        self.api.is_connected.return_value = self.api.session.connected = True
        self.api.session.sync.enabled = True
        self.api.session.players.bot.frozen = False
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getbottargetposition.return_value = None
        self.canister = dialog("Покупка канистры", "Канистра на этой заправке стоит 500 руб Вы хотите купить ее?")

    def at(self, stage, track, model, interior, completed=True):
        self.work.enter(stage, station_call_complete=completed)
        self.api.getbotposition.return_value = routes()[stage + ".walk"]["points"][-1]
        self.api.getbotinterior.return_value = interior
        row = dict(model_id=model, spawn_type=23, **dict(zip("xyz", endpoint(track))))
        self.api.getallpickups.return_value = {93: row}
        return row

    def pickup(self):
        self.work.pickup_tick(self.api, self.work.stage, current=lambda: True)

    def test_compatible_endpoints_and_only_current_unique_pickup(self):
        for stage, key, model, interior in (("canister", "canister", 1650, 0), ("uniform", "locker", 1275, 1),
                                            ("quit_mine", "foreman", 1275, 3), ("exit_mine", "mine_exit", 1318, 3)):
            with self.subTest(stage=stage):
                row = self.at(stage, key, model, interior)
                for bad in ({}, {7: row, 8: row}, {7: dict(row, spawn_type=0)},
                            {7: dict(row, model_id=0)}, {7: dict(row, y=row["y"]+4)}):
                    self.api.getallpickups.return_value = bad
                    self.pickup()
                self.api.getallpickups.side_effect = [{7: row}, {8: row}]
                self.pickup()
                self.api.SendPickup.assert_not_called()
                self.api.getallpickups.side_effect = None
                self.api.getallpickups.return_value = {8: row}
                self.pickup()
                self.work.enter(stage)
                self.pickup()
                self.api.SendPickup.assert_called_once_with(8)
                self.api.SendPickup.reset_mock()

    def test_incomplete_call_or_failed_pickup_cannot_authorize_purchase(self):
        for completed in (False, True):
            self.work = TutorialWork()
            self.at("canister", "canister", 1650, 0, completed)
            self.api.SendPickup.return_value = False
            self.pickup()
            self.pickup()
            self.work.shown(*self.canister.values())
            self.assertFalse(self.work.dialog_allowed(self.api, "canister", self.canister))
            self.assertEqual(self.api.SendPickup.call_count, int(completed))

    def test_only_new_dialog_after_interaction_at_the_pump(self):
        self.at("canister", "canister", 1650, 0)
        self.work.shown(*self.canister.values())
        self.pickup()
        self.assertFalse(self.work.dialog_allowed(self.api, "canister", self.canister))
        self.work.shown(*self.canister.values())
        self.assertTrue(self.work.dialog_allowed(self.api, "canister", self.canister))
        self.assertFalse(self.work.dialog_allowed(self.api, "canister", dict(self.canister, dialog_id=7)))
        self.api.getbotposition.return_value = endpoint("pull_out")
        self.assertFalse(self.work.dialog_allowed(self.api, "canister", self.canister))

    def test_mine_progress_and_shift_are_separate_events(self):
        self.work.enter("uniform")
        self.work.ui(31, dict(o=1, g=1, p_title="Раскопка руды", p_start=50, p_max=100, p_max_bar=100))
        self.work.ui(31, dict(o=1, g=2))
        self.assertTrue(self.work.report["mine_wait_input"])
        self.work.enter("deliver_ore")
        self.assertTrue(self.work.report["ore_task_seen"])
        self.assertNotIn("ore_delivered_kg", self.work.report)
        d = dialog("Рабочий день - Завершен", "Рабочий день был завершён.", "Хорошо", "")
        self.api.getbotinterior.return_value = 3
        self.api.getbotposition.return_value = endpoint("locker")
        self.work.shown(*d.values())
        self.assertFalse(self.work.dialog_allowed(self.api, "deliver_ore", d))
        self.api.getbotposition.return_value = endpoint("belt")
        self.assertTrue(self.work.dialog_allowed(self.api, "deliver_ore", d))
        self.work.message("Вы доставили руду {FFFF00}17 кг")
        self.work.enter("quit_mine")
        self.work.message("Ваш рабочий день завершен. Было добыто 17 кг. руды и заработано 250 рублей.")
        self.assertEqual(self.work.report["ore_delivered_kg"], 17)
        self.assertEqual(self.work.report["shift_rubles"], 250)
