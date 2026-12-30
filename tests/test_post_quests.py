"""Offline regressions for the headless post-story quest controller."""
import unittest
from unittest.mock import Mock

from post_quests import PostQuestController


class FakeAPI:
    def __init__(self):
        self.session = self
        self.calls = []

    def send_json(self, screen, data, **kwargs):
        self.calls.append((screen, data, kwargs))
        return True

    def getbotposition(self):
        return (0.0, 0.0, 0.0)

    def getbotinterior(self):
        return 0


class PostQuestControllerTests(unittest.TestCase):
    def controller(self):
        api = FakeAPI()
        controller = PostQuestController(start_delay=0, clock=lambda: 0)
        controller.start(api, now=0)
        return controller, api

    def test_gps_child_uses_requested_caption_not_root_row_number(self):
        controller, api = self.controller()
        controller._quest_menu_pick = (
            "gps-nearest", "найти ближайший магазин аксессуаров", 10.0,
        )
        # The root row and child row have different numbers.  Using the root
        # number for the child response would make this selection impossible.
        controller._handle_dialog("GPS", "1. Другое\n2. Поиск ближайших мест")
        controller._now = 0.2
        controller._run_actions()
        controller._handle_dialog(
            "Поиск ближайших мест", "1. Найти ближайший магазин аксессуаров",
        )
        controller._now = 0.4
        controller._run_actions()

        responses = [call for call in api.calls if call[0] == 10]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0][1]["l"], 1)
        self.assertEqual(responses[1][1]["i"], "1. Найти ближайший магазин аксессуаров")
        self.assertEqual(responses[1][1]["l"], 0)

    def test_same_helper_caption_is_accepted_after_chain_transition(self):
        controller, _ = self.controller()
        controller.chain_step = "bank"
        controller._on_goal("Вернуться к помощнику")
        self.assertTrue(controller.quest_reward_pending)

        # Bank -> skin is a new quest even though the server repeats exactly
        # the same goal caption.  Clear the flag to make the assertion prove
        # that the second event was handled rather than merely left over.
        controller.chain_step = "skin"
        controller.quest_reward_pending = False
        controller._on_goal("Вернуться к помощнику")
        self.assertTrue(controller.quest_reward_pending)

    def test_final_balance_timeout_is_not_completion(self):
        controller, _ = self.controller()
        controller.chain_step = "post"
        controller.post_phase = "final_cash_wait"
        controller.post_cash_since = 0.0
        controller._post_watchdog(20.0)
        self.assertTrue(controller.failed)
        self.assertFalse(controller.completed)

    def test_final_balance_acknowledgement_can_complete(self):
        controller, _ = self.controller()
        controller.chain_step = "post"
        controller.post_phase = "final_cash_wait"
        controller._post_finish_chain(acknowledged=True)
        self.assertTrue(controller.completed)
        self.assertFalse(controller.failed)

    def test_only_immediate_duplicate_dialog_is_suppressed(self):
        controller, _ = self.controller()
        for name in (
            "_pick_quest_menu", "_create_quest_bank_account",
            "_confirm_quest_shop", "_post_dialog", "_transfer_dialog",
        ):
            setattr(controller, name, Mock())
        controller._now = 1.0
        controller._handle_dialog("GPS", "1. Поиск ближайших мест")
        controller._now = 1.1
        controller._handle_dialog("GPS", "1. Поиск ближайших мест")
        self.assertEqual(controller._pick_quest_menu.call_count, 1)

        # A genuinely reopened dialog after the suppression window must still
        # be processed (for example, a bank menu shown again).
        controller._now = 1.6
        controller._handle_dialog("GPS", "1. Поиск ближайших мест")
        self.assertEqual(controller._pick_quest_menu.call_count, 2)


if __name__ == "__main__":
    unittest.main()
