import math
import struct
import unittest
from unittest.mock import Mock, patch

from slava.routes import Drive, ROUTES
from slava.tutorial import Tutorial, GOALS, SHOP


class TutorialTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.getbottargetposition.return_value = None
        self.api.getbotposition.return_value = SHOP
        self.api.getbotinterior.return_value = 1
        self.api.getbotsyncstate.return_value = "onfoot"
        self.q = Tutorial(Mock())
        self.q.bind(self.api)
        self.clock = patch("slava.tutorial.time.monotonic", return_value=100)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def advance(self, seconds):
        self.now.return_value += seconds
        self.q.tick(False, None, {})

    def test_all_goals_and_duplicate_events(self):
        self.assertEqual(len(GOALS), 30)
        for i, name in enumerate(GOALS, 1):
            self.q.ui(39, {"o": 1, "mq": name})
            self.q.ui(39, {"o": 1, "mq": "{FFFFFF}" + name.upper()})
            self.assertEqual(self.q.stage, i)
        self.q.reset()
        self.assertEqual(self.q.stage, 0)
        self.assertFalse(self.q.pending)

    def test_each_recording_and_per_bot_cursors(self):
        self.assertEqual(len(ROUTES), 8)
        for key in ROUTES:
            d, other = Drive(key), Drive(key)
            self.assertIs(d.frames, other.frames)
            player = Mock()
            player.get_current_vehicle_id.return_value = 72
            start = struct.unpack_from("<3f", d.frames[0], 25)
            player.get_position.return_value = start
            self.assertTrue(d.advance(player, 0, True))
            for i in range(len(d.frames)):
                if d.done:
                    break
                d.advance(player, 200, True)
            self.assertTrue(d.done)
            self.assertEqual(other.index, -1)
            end = struct.unpack_from("<3f", d.frames[-1], 25)
            self.assertEqual(player.update_vehicle_position.call_args.args, end)
            self.assertGreater(math.dist(start, end), 10)

    def test_shop(self):
        self.q.goal(GOALS[7])
        self.api.getallpickups.return_value = {9: dict(zip(("x", "y", "z"), SHOP))}
        self.q.interact = Mock()
        self.q.dialog("Магазин 24/7", "2. Аптечка")
        for _ in range(6):
            self.advance(0.31)
        self.assertGreaterEqual(self.api.SendPickup.call_count, 5)
        self.q.interact.assert_called_once()
        self.api.session.send_json.assert_called_with(10, {"r": 1, "i": "2. Аптечка", "l": 1},
                                                      packet_name="interface_tutorial")
        self.q.goal(GOALS[8])
        self.advance(1)
        self.api.open_inventory.assert_called_once()
        self.q.ui(33, {"o": 1, "it": [22, 1, 4, 0, 0]})
        self.advance(3)
        self.assertEqual(self.api.session.send_json.call_args.args[1]["s"], 4)

    def test_stage_change_cancels_stale_reply_and_manual_override(self):
        self.q.goal(GOALS[0])
        self.q.ui(63, {"t": 1, "b": [{"bk": 1}]})
        self.q.goal(GOALS[1])
        self.advance(5)
        self.api.session.send_json.assert_not_called()
        self.q.ui(3, {"o": 1, "m": 100000})
        self.q.manual()
        self.advance(2)
        self.api.session.send_json.assert_not_called()
        self.q.ui(39, {"o": 1, "mq": GOALS[2]})
        self.assertEqual(self.q.status, "running")

    def test_skip_and_reward(self):
        self.q.goal(GOALS[21])
        self.q.ui(13, {"o": 1, "s": 71, "t": 5, "k": "Да"})
        self.advance(1.2)
        self.q.ui(13, {"not": 1})
        self.assertEqual(self.q.drive.key, 22)
        self.q.goal(GOALS[29])
        self.q.interact = Mock()
        self.advance(1)
        self.q.interact.assert_called_once_with(struct.pack("<IB", 14, 2))
        self.q.ui(127, {"o": 1, "cdata": [{"id": i} for i in range(1, 5)]})
        self.advance(1)
        self.advance(1)
        self.assertEqual(self.api.session.send_json.call_args.args[1]["cmd"], 4)
        self.assertNotEqual(self.q.status, "completed")
        self.q.ui(13, {"o": 1, "i": "Получено 20000"})
        self.advance(11)
        self.assertEqual(self.q.status, "completed")
