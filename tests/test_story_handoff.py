"""Check the transitions between RakSAMP captions and RakBot actions offline."""
import unittest
from unittest.mock import Mock

from story_actions import dialog_choice, foreman_answer
from story_guard import MILESTONES, StoryGuard
from story_interfaces import StoryMenus
from story_shop import FIRST_DOOR, waiting_for_shop_call


def through(stage):
    guard = StoryGuard()
    for milestone in MILESTONES:
        guard.observe(milestone["task"])
        if milestone["id"] == stage:
            return guard
    raise AssertionError(stage)


class QuestTransitions(unittest.TestCase):
    def test_first_boarding_and_engine_captions(self):
        guard = through("parking")
        guard.observe("Сесть в ласточку дяди Славы")
        self.assertEqual(guard.snapshot()["stage_id"], "enter_first")
        for caption in ("Завести двигатель автомобиля", "Запустите двигатель", "Завести автомобиль"):
            guard.observe(caption)
            self.assertTrue(guard.allowed)
            self.assertEqual(guard.snapshot()["stage_id"], "start_engine")
        guard.observe("Отправьтесь в магазин 24/7")
        self.assertEqual(guard.snapshot()["stage_id"], "drive_shop")
        guard.observe("Запустите двигатель")
        self.assertFalse(guard.allowed)

    def test_same_boarding_caption_uses_last_confirmed_location(self):
        for previous, expected in (("exit_shop", "enter_style_car"),
                                   ("exit_second_shop", "enter_second_car"),
                                   ("exit_mine", "enter_return_car")):
            with self.subTest(previous=previous):
                guard = through(previous)
                guard.observe("Сядьте в автомобиль")
                self.assertTrue(guard.allowed)
                self.assertEqual(guard.snapshot()["stage_id"], expected)

    def test_delivery_aliases_do_not_skip_a_shift(self):
        for caption in ("Сдайте руду на пункт", "Сдать руду на пункт", "Сдать руду на ленту"):
            guard = through("uniform")
            guard.observe(caption)
            self.assertEqual(guard.snapshot()["stage_id"], "deliver_ore")
            self.assertTrue(guard.allowed)
            early = through("enter_mine")
            early.observe(caption)
            self.assertFalse(early.allowed)

    def test_completion_waits_for_both_message_and_reward(self):
        guard = through("return_final")
        message = "Ты успешно завершил стартовое обучение!"
        self.assertFalse(guard.confirm_completion(message, claiming=True))
        guard.observe(MILESTONES[-1]["task"])
        self.assertFalse(guard.finish_claim())
        self.assertFalse(guard.confirm_completion(message, claiming=True))
        self.assertFalse(guard.completed)
        self.assertTrue(guard.allowed)
        self.assertTrue(guard.finish_claim())
        self.assertTrue(guard.completed)
        self.assertFalse(guard.allowed)
        self.assertFalse(guard.finish_claim())


class MineTransitions(unittest.TestCase):
    name = "Прораб - Кириллыч"

    def test_formatted_tour_and_last_reply(self):
        for body, label in (
            ("Ну здарова! Крепыши нам нужны, давай я тебе устрою экскурсию?", "Да"),
            ("Во-первых, тебе нужно переодеться.", "Далее"),
            ("Здесь тебе и предстоит попотеть.", "Далее"),
            ("После того как выкопал руду, её нужно отнести на ленту сдачи.", "Далее"),
            ("Ладно... думаю я тебе всё доходчиво объяснил, приступай.", "За работу!"),
        ):
            with self.subTest(body=body):
                npc = self.name, f'<font color="#ffffff">{body}</font>', [{"text": label, "key": 7}]
                self.assertEqual(foreman_answer("enter_mine", npc), 7)
                self.assertIsNone(foreman_answer("quit_mine", npc))

    def test_unrelated_text_or_ambiguous_keys_do_not_advance(self):
        npc = self.name, "Выберите другой объект.", [{"text": "Далее", "key": 0}]
        self.assertIsNone(foreman_answer("uniform", npc))
        for key in (5, False, -1, "7"):
            buttons = [{"text": "Уволиться", "key": 5}, {"text": "Остаться", "key": key}]
            npc = self.name, "Уже хочешь уволиться? Быстро однако...", buttons
            self.assertIsNone(foreman_answer("quit_mine", npc))

    def test_only_acknowledge_an_ended_shift(self):
        dialog = dict(dialog_id=3, dialog_style=0, dialog_title="Рабочий день – завершён",
                      dialog_info="Рабочий день был завершён.", dialog_button1="Хорошо")
        self.assertEqual(dialog_choice("quit_mine", dialog), {"r": 1, "i": ""})
        self.assertIsNone(dialog_choice("quit_mine", dict(dialog, dialog_button2="Отмена")))
        self.assertIsNone(dialog_choice("deliver_ore", dict(dialog, dialog_info="Завершить рабочий день?")))


class ShopCall(unittest.TestCase):
    def test_approach_and_release_on_confirmed_destination(self):
        api = Mock()
        api.getbotsyncstate.return_value = "vehicle"
        api.getbotinterior.return_value = 0
        menus = StoryMenus()
        menus.enter("drive_shop")
        for x, y, expected in ((2237.89, -2094, False), (2251, -2093.1, False), (2237.89, -2093.1, True)):
            api.getbotposition.return_value = (x, y, 21.04)
            self.assertEqual(waiting_for_shop_call(menus, api), expected)
        api.getbotsyncstate.return_value = "onfoot"
        self.assertFalse(waiting_for_shop_call(menus, api))
        api.getbotsyncstate.return_value = "vehicle"
        api.getbotinterior.return_value = 1
        self.assertFalse(waiting_for_shop_call(menus, api))
        api.getbotinterior.return_value = 0
        menus.slava_answered = menus.shop_call_wait = True
        menus.shop_destination((0, 0, 0))
        self.assertTrue(waiting_for_shop_call(menus, api))
        menus.shop_destination(FIRST_DOOR)
        self.assertFalse(waiting_for_shop_call(menus, api))
