"""Second 24/7 counter with lost replies, stale snapshots and interrupted movement."""
import unittest
from unittest.mock import Mock, call, patch

from story_actions import StoryActions
from story_routes import routes
from story_shop import SHOP_EXIT


POSITION = (1546.99, 414.63, 1001.04)
COUNTER = dict(model_id=1314, spawn_type=23, x=1547.13, y=414.24, z=1001.04)
STORE = dict(dialog_id=0, dialog_style=4, dialog_title="{0099FF}Магазин 24/7",
             dialog_info="1. Аптечка\t300 руб\n2. Ремонтный набор\t{00CC00}790 руб",
             dialog_button1="Купить", dialog_button2="", updated_at=10)


class RepairPurchase(unittest.TestCase):
    def setUp(self):
        clock = patch("time.monotonic", return_value=0)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        self.actions = StoryActions()
        self.api = Mock()
        self.api.session.connected = self.api.session.sync.enabled = True
        self.api.session.players.bot.frozen = False
        self.api.getbotinterior.return_value = 1
        self.api.getbotposition.return_value = POSITION
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getbottargetposition.return_value = None
        self.api.GetDialog.return_value = None
        self.api.getallpickups.return_value = {37: dict(COUNTER)}
        self.api.SendPickup.return_value = self.api.pickup_interact.return_value = None
        self.api.SendDialogResponse.return_value = True

    def tick(self, at, *, current=lambda: True, stage="repair_buy"):
        self.now.return_value = at
        return self.actions.tick_shop(self.api, stage, [], self.api.getbotposition(), True, current=current)

    def dialog(self, at, menu=STORE, **kwargs):
        self.now.return_value = at
        self.api.GetDialog.return_value = menu
        return self.actions.tick_dialog(self.api, "repair_buy", menu, **kwargs)

    def test_never_uses_an_ambiguous_point_or_a_door_as_a_cashier(self):
        for rows in ({11: COUNTER, 12: COUNTER}, {11: dict(COUNTER, model_id=19132)},
                     {11: dict(COUNTER, pickup_id=42)}, {11: dict(COUNTER, spawn_type=5)}, None):
            self.api.getallpickups.return_value = rows
            self.tick(0)
        self.api.SendPickup.assert_not_called()
        self.api.pickup_interact.assert_not_called()
        self.api.sendchat.assert_not_called()
        self.api.getallpickups.return_value = {11: COUNTER}
        self.assertIn("пикап кассы ID 11", self.tick(1))
        self.api.SendPickup.assert_called_once_with(11)

    def test_recheck_counter_id_and_position_after_synchronization(self):
        for replacement in ({}, {91: COUNTER}, {37: dict(COUNTER, x=1547.25)}):
            self.api.getallpickups.return_value = {37: COUNTER}
            self.api.session.sync.send_player_sync.side_effect = lambda: setattr(
                self.api.getallpickups, "return_value", replacement)
            self.tick(0)
        self.api.SendPickup.assert_not_called()
        self.api.pickup_interact.assert_not_called()
        self.api.session.sync.send_player_sync.side_effect = None
        self.api.getallpickups.return_value = {91: COUNTER}
        self.assertIn("1/3", self.tick(1))
        self.api.SendPickup.assert_called_once_with(91)
        self.api.sendchat.assert_not_called()

    def test_context_button_yields_to_a_late_pickup_then_buys_only_once(self):
        self.api.getallpickups.return_value = {}
        self.assertIn("кнопка взаимодействия", self.tick(0))
        self.api.pickup_interact.assert_called_once_with(18)
        self.api.getallpickups.return_value = {99: COUNTER}
        self.tick(4.99)
        self.api.SendPickup.assert_not_called()
        self.tick(5)
        self.dialog(6)
        self.tick(11)
        self.dialog(11.64)
        self.api.GetDialog.return_value = None
        self.tick(20)
        self.api.SendPickup.assert_called_once_with(99)
        self.api.pickup_interact.assert_called_once_with(18)
        self.api.sendchat.assert_not_called()
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=1)

    def test_counter_appearing_during_button_sync_has_priority_on_next_tick(self):
        self.api.getallpickups.return_value = {}
        self.api.session.sync.send_player_sync.side_effect = lambda: setattr(
            self.api.getallpickups, "return_value", {82: COUNTER})
        self.tick(0)
        self.api.pickup_interact.assert_not_called()
        self.api.SendPickup.assert_not_called()
        self.assertIn("1/3", self.tick(.1))
        self.api.SendPickup.assert_called_once_with(82)

    def test_missing_menu_reopens_at_the_recorded_position_but_never_buys_blindly(self):
        self.api.getbotposition.return_value = routes()["repair_buy.walk"]["points"][-1]
        self.assertIn("1/3", self.tick(0))
        self.tick(1.14)
        self.api.MoveToCoord.assert_called_once()
        self.api.getbotposition.return_value = POSITION
        self.tick(4.99)
        self.api.SendPickup.assert_called_once_with(37)
        self.api.pickup_interact.assert_not_called()
        self.assertIn("2/3", self.tick(5))
        self.tick(9.99)
        self.api.pickup_interact.assert_called_once_with(37)
        self.assertIn("3/3", self.tick(10))
        self.assertIn("список не открылся", self.tick(15))
        for at in (16, 20, 120):
            self.assertIsNone(self.tick(at))
        self.api.sendchat.assert_not_called()
        self.assertEqual(self.api.pickup_interact.call_args_list, [call(37), call(18)])
        self.assertEqual(self.api.session.sync.send_player_sync.call_count, 3)
        self.api.SendPickup.assert_called_once_with(37)
        self.api.SendDialogResponse.assert_not_called()
        # A late reply to the last interaction is still a usable live menu.
        self.dialog(121)
        self.dialog(127)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=1)

    def test_unchanged_medkit_window_cannot_be_used_as_a_repair_list(self):
        self.api.GetDialog.return_value = STORE
        self.actions.tick_dialog(self.api, "medkit_buy", STORE)
        self.tick(0)
        self.dialog(1)
        self.dialog(8)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=0)
        fresh = dict(STORE, updated_at=11)
        self.dialog(9, fresh)
        self.dialog(14.62, fresh)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=0)
        self.dialog(14.64, fresh)
        self.dialog(30, dict(fresh, updated_at=12))
        self.tick(35)
        self.assertEqual(self.api.SendDialogResponse.call_args_list, [call(r=1, l=0), call(r=1, l=1)])
        self.api.SendPickup.assert_called_once_with(37)
        self.api.sendchat.assert_not_called()

    def test_replaced_list_without_callback_uses_the_new_row_and_a_new_timer(self):
        self.tick(0)
        self.dialog(1)
        replacement = dict(STORE, dialog_info="Ремонтный набор\t790 руб\nАптечка\t300 руб", updated_at=12)
        self.dialog(2, replacement)
        self.dialog(7.62, replacement)
        self.api.SendDialogResponse.assert_not_called()
        prepare = Mock()
        self.dialog(7.64, replacement, before_repair_buy=prepare)
        self.dialog(12, replacement, before_repair_buy=prepare)
        prepare.assert_called_once_with()
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=0)

    def test_unrelated_or_ambiguous_window_never_allows_a_purchase_or_reopening(self):
        self.tick(0)
        for menu in (dict(STORE, dialog_title="Иное"), dict(STORE, dialog_button1="Пропустить"),
                     dict(STORE, dialog_info="Ремонтный набор\nРемонтный набор"),
                     dict(STORE, dialog_info="Ремонтный набор\t900 руб")):
            self.dialog(1, menu)
            self.dialog(10, menu)
            self.tick(11)
        self.api.SendDialogResponse.assert_not_called()
        self.api.SendPickup.assert_called_once_with(37)
        self.api.pickup_interact.assert_not_called()
        self.api.sendchat.assert_not_called()

    def test_retry_rechecks_live_player_and_current_task_after_sync(self):
        self.tick(0)
        self.api.getbotposition.return_value = SHOP_EXIT
        self.tick(5)
        self.api.getbotposition.return_value = POSITION
        self.api.getbottargetposition.return_value = POSITION
        self.tick(6)
        self.api.getbottargetposition.return_value = None
        self.api.getbotinterior.return_value = 0
        self.tick(7)
        self.api.getbotinterior.return_value = 1
        self.api.session.players.bot.frozen = True
        self.tick(8)
        self.api.session.players.bot.frozen = False
        self.tick(9, current=lambda: False)
        self.tick(10, current=Mock(side_effect=[True, False]))
        self.api.SendPickup.assert_called_once_with(37)
        self.api.pickup_interact.assert_not_called()
        self.api.session.sync.send_player_sync.side_effect = lambda: setattr(self.api.GetDialog, "return_value", STORE)
        self.tick(11)
        self.api.SendPickup.assert_called_once_with(37)
        self.api.pickup_interact.assert_not_called()
        self.dialog(11)
        self.dialog(17)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=1)

    def test_manual_choice_and_close_during_delay_cannot_trigger_another_purchase(self):
        self.tick(0)
        self.dialog(1)
        self.actions.shop_dialog_closed(manual_dialog=STORE, row=1)
        self.actions.answered_dialog = dict(STORE)
        self.tick(10)
        self.dialog(11, dict(STORE, updated_at=12))
        self.dialog(17, dict(STORE, updated_at=12))
        self.api.SendPickup.assert_called_once_with(37)
        self.api.pickup_interact.assert_not_called()
        self.api.SendDialogResponse.assert_not_called()

    def test_close_cancels_snapshot_and_resets_the_selection_clock(self):
        self.tick(0)
        self.dialog(1)
        self.actions.shop_dialog_closed()
        self.dialog(7)
        self.api.SendDialogResponse.assert_not_called()
        self.api.GetDialog.return_value = None
        self.tick(8)
        self.dialog(9)
        self.dialog(14.6)
        self.api.SendDialogResponse.assert_not_called()
        self.dialog(14.7)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=1)

    def test_only_the_opening_can_be_retried_after_a_transport_failure(self):
        self.api.SendPickup.return_value = False
        self.api.pickup_interact.side_effect = [OSError(), None]
        self.assertIn("отклонён", self.tick(0))
        self.assertIn("OSError", self.tick(5))
        self.tick(10)
        self.api.SendDialogResponse.side_effect = OSError()
        self.dialog(11)
        self.dialog(17)
        self.dialog(24)
        self.api.GetDialog.return_value = None
        self.tick(30)
        self.api.SendDialogResponse.assert_called_once_with(r=1, l=1)
        self.api.SendPickup.assert_called_once_with(37)
        self.assertEqual(self.api.pickup_interact.call_args_list, [call(37), call(18)])
        self.api.sendchat.assert_not_called()

    def test_first_shop_keeps_its_original_single_command(self):
        for at in (0, 5, 10, 30):
            self.tick(at, stage="medkit_buy")
        self.api.sendchat.assert_called_once_with("/buy")
        self.api.MoveToCoord.assert_not_called()
