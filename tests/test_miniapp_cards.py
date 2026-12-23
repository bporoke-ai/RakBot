import json
import unittest
from unittest.mock import Mock

from miniapp_cards import bot_card


class BotCardTests(unittest.TestCase):
    def setUp(self):
        self.entry = dict(process=Mock(), nick="Ivan", endpoint="example.org:7777", proxy=True)
        self.entry["process"].poll.return_value = None

    def test_story(self):
        self.entry.update(story=True, registering=True, launch_timeout=True)
        details = dict(state="submitted", in_world=True, tutorial_task="К киоску",
                       story_action_status="В пути", story_route={"remaining": 1.5},
                       story_progress=dict(stage=2, total=20, blocked="Нет маркера"),
                       character=dict(position=[1, 2, 3], health=99.5, money=0),
                       events=["Старт"], tutorial_trace=["Движение"])
        self.assertEqual(bot_card(3, self.entry, details, 1536), {
            "id": 3, "nick": "Ivan", "endpoint": "example.org:7777", "proxy": True,
            "mode": "slava", "alive": True, "online": True, "state": "submitted",
            "label": "В игре", "task": "К киоску", "action": "В пути", "problem": "Нет маркера",
            "stage": 2, "total": 20, "completed": False, "health": 99.5, "money": 0,
            "ram": 1.5, "position": [1, 2, 3], "remaining": 1.5, "events": ["Старт", "Движение"],
        })

    def test_world_and_process(self):
        details = dict(state="authenticated", position=[0, 0, 0], screen_text=["Задание: вход"])
        self.assertTrue(bot_card(1, self.entry, details, None)["online"])
        details["in_world"] = False
        self.assertFalse(bot_card(1, self.entry, details, None)["online"])
        details["in_world"] = True
        self.entry["process"].poll.return_value = 0
        card = bot_card(1, self.entry, details, None)
        self.assertFalse(card["online"])
        self.assertFalse(card["alive"])
        self.assertEqual(card["mode"], "existing")

    def test_timeout_and_failure(self):
        self.entry.update(registering=True, launch_timeout=True)
        card = bot_card(1, self.entry, {}, None)
        self.assertEqual(card["mode"], "auto")
        self.assertIn("Тайм-аут", card["label"])
        details = dict(state="connection_failed", failure={"reason": "Отказ"})
        self.assertEqual(bot_card(1, self.entry, details, None)["problem"], "Отказ")

    def test_invalid_data_and_private_fields(self):
        self.entry.update(password="secret", proxy="user:secret@proxy")
        details = dict(character={"health": True, "money": float("inf")}, screen_text=42,
                       position=[0, float("nan"), 1], state="authenticated", story_route=[],
                       story_progress={"stage": False, "total": 5.2}, inventory=["secret"],
                       events=["a" * 1000] * 30 + [{"secret": 1}, "password=secret"],
                       tutorial_trace=["socks5://user:secret@host"])
        card = bot_card(1, self.entry, details, float("nan"))
        self.assertNotIn("secret", json.dumps(card, allow_nan=False))
        for key in ("position", "money", "health", "ram", "stage", "total", "remaining"):
            self.assertIsNone(card[key])
        self.assertLessEqual(len(card["events"]), 8)
        self.assertLessEqual(len(card["events"][0]), 240)
