"""Second 24/7 overlay events. Tests use an offline client and a simulated clock."""
import unittest
from unittest.mock import Mock, call, patch

from story_interfaces import StoryMenus


class Interfaces:
    SHOP_FOOD, INVENTORY, CASES, REWARD, NOTIFICATION = 3, 33, 73, 74, 13


class RepairGuides(unittest.TestCase):
    def setUp(self):
        clock = patch("time.monotonic", return_value=0)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        self.ui = StoryMenus()
        self.ui.enter("repair_buy")
        self.api = Mock()
        self.api.session.send_json.return_value = True

    def guide(self, **data):
        self.ui.receive(87, data, Interfaces)

    def send(self):
        prompt = self.ui.next_prompt(1, frozen=True)
        self.assertIsNotNone(prompt)
        self.ui.start_prompt(prompt)
        self.assertTrue(prompt.send(self.api))
        self.ui.sent_prompt(prompt)
        return prompt

    def test_old_cashier_guides_release_purchase_without_an_echo(self):
        for key in (21, "22", 23, 2, "shop-help"):
            self.guide(o=1, id=key)
            self.assertTrue(self.ui.shop_guide_pending)
            self.assertEqual(self.send().values, (str(key), 0))
            self.assertFalse(self.ui.shop_guide_pending)
            self.guide(o=1, id=key)
            self.now.return_value += 4
            self.assertIsNone(self.ui.next_prompt(1, frozen=True))
        self.assertEqual([c.args for c in self.api.session.send_json.call_args_list],
                         [(87, {"c": 1})] * 5)
        self.api.SendDialogResponse.assert_not_called()
        self.api.send_notification_response.assert_not_called()

    def test_page_change_supersedes_timer_and_stale_close(self):
        self.guide(o=1, id=24, page=0)
        self.now.return_value = 1
        self.guide(o=1, id="24", page=1)
        self.guide(c=1, id=24, page=0)
        self.now.return_value = 2.64
        self.assertIsNone(self.ui.next_prompt())
        self.ui.enter("exit_second_shop")
        self.guide(o=1, id=24, page=1)
        self.now.return_value = 3.64
        self.assertEqual(self.send().values, ("24", 1))
        self.assertTrue(self.ui.shop_guide_pending)
        self.now.return_value = 4.24
        self.assertIsNone(self.ui.trip_wait())
        self.assertFalse(self.ui.shop_guide_pending)
        self.guide(o=1, id=24, page=2)
        self.now.return_value = 7
        self.assertEqual(self.send().values, ("24", 2))
        self.assertIsNotNone(self.ui.trip_wait())

    def test_purchase_reopens_same_guide_even_if_first_close_was_not_echoed(self):
        self.guide(o=1, id=24)
        self.now.return_value = 2.64
        self.send()
        self.now.return_value = 10
        self.ui.before_repair_purchase()
        self.guide(o=1, id=24)
        self.ui.enter("exit_second_shop")
        self.assertTrue(self.ui.shop_guide_pending)
        self.now.return_value = 12.63
        self.assertIsNone(self.ui.next_prompt())
        self.now.return_value = 12.65
        self.send()
        self.assertEqual(self.api.session.send_json.call_count, 2)
        self.assertEqual(self.ui.repair_closes[("24", 0)], 2)
        self.assertIsNotNone(self.ui.trip_wait())

    def test_explicit_reopens_are_bounded_per_page_across_purchase(self):
        for _ in range(3):
            self.guide(o=1, id="hint", page=1)
            self.send()
            self.guide(o=0, id="hint")
        self.ui.enter("exit_second_shop")
        self.guide(o=1, id="hint", page=2)
        self.send()
        self.guide(o=1, id="hint", page=1)
        self.assertIsNone(self.ui.next_prompt())
        self.assertIn("повтор отключён", self.ui.trip_wait())
        self.assertEqual(self.api.session.send_json.call_count, 4)

    def test_failed_close_does_not_retry_vehicle_hint_in_second_store(self):
        self.guide(o=1, id=21)
        prompt = self.ui.next_prompt()
        self.ui.start_prompt(prompt)
        self.ui.enter("exit_second_shop")
        self.ui.failed_prompt(prompt, "Ошибка отправки")
        self.now.return_value = 30
        self.assertIn("Ошибка отправки", self.ui.trip_wait())
        self.assertIsNone(self.ui.next_prompt(1, frozen=True))

    def test_invalid_guides_and_handoff_to_car_have_no_delayed_click(self):
        for data in ({"o": 1}, {"o": 1, "id": True}, {"o": 1, "id": -1},
                     {"o": 1, "id": 24, "page": -1}, {"o": 1, "id": 24, "page": False}):
            self.guide(**data)
            self.assertIsNone(self.ui.next_prompt())
            self.assertFalse(self.ui.shop_guide_pending)
        self.guide(o=1, id=98)
        self.ui.enter("exit_second_shop")
        self.assertTrue(self.ui.shop_guide_pending)
        self.ui.enter("enter_second_car")
        self.assertIsNone(self.ui.next_prompt())

    def test_only_acknowledge_current_goal_and_progress_banners(self):
        def banner(text, **overrides):
            data = dict(o=1, t=3, s=-1, i=text, b=0)
            self.ui.receive(13, {**data, **overrides}, Interfaces)

        banner("Цель изменена")
        banner("Хочешь пропустить поездку?", k="Да")
        banner("Прогресс сохранён", k="Да", b=2)
        banner("Цель изменена", t=5, b=3)
        banner("Цель изменена", s=2, b=1)
        banner("Прогресс сохранён", b=True)
        self.assertIsNone(self.ui.next_prompt())
        banner("Прогресс сохранён", b=77)
        banner("Цель изменена", b=1)
        self.ui.enter("exit_second_shop")
        self.send()
        self.send()
        banner("Цель изменена", b=1)
        self.assertIsNone(self.ui.next_prompt())
        self.assertEqual(self.api.session.send_json.call_args_list, [
            call(13, {"b": button, "s": -1, "t": 1}, packet_name="interface_notification_response")
            for button in (77, 1)])
        self.api.send_notification_response.assert_not_called()

    def test_failed_banner_does_not_block_purchase_or_retry(self):
        for text in ("Прогресс сохранён", "Цель изменена"):
            self.ui.receive(13, dict(o=1, t=3, s=-1, i=text, b=1), Interfaces)
            prompt = self.ui.next_prompt()
            self.ui.start_prompt(prompt)
            self.ui.failed_prompt(prompt, "Ошибка отправки")
            self.assertIsNone(self.ui.next_prompt())
            self.assertIsNone(self.ui.trip_wait())
            self.assertFalse(self.ui.shop_guide_pending)
        self.guide(o=1, id=22)
        self.assertEqual(self.send().values, ("22", 0))
