import unittest
from story_gps import GPSFeed

class GPSTests(unittest.TestCase):
    def test_scoped_feed(self):
        f=GPSFeed()
        f.enter("parking")
        f.set_checkpoint([100,0,0,3])
        f.enter("drive_shop")
        self.assertIsNone(f.snapshot()["goal"])
        f.set_icon(1,{"position":[10,0,0],"type":85,"style":0})
        self.assertEqual(f.snapshot()["goal"],(10,0,0))
        f.set_icon(2,{"position":[20,0,0],"type":85,"style":0})
        self.assertTrue(f.snapshot()["ambiguous"])
        self.assertIsNone(f.snapshot()["goal"])
        f.set_checkpoint([30,0,0,1])
        self.assertEqual(f.snapshot()["goal"],(30,0,0))
        f.set_race({"position":[5,0,0],"next":[10,0,0]})
        self.assertEqual(f.snapshot()["race"],((5,0,0),(10,0,0)))
        f.enter("drive_style")
        self.assertIsNone(f.snapshot()["race"])
        self.assertIsNone(f.snapshot()["goal"])
    def test_icon_removal(self):
        f=GPSFeed(); f.enter("drive_shop")
        f.set_icon(1,{"position":[10,0,0],"type":85,"style":0})
        f.set_icon(1,None)
        self.assertIsNone(f.snapshot()["goal"])

    def test_fallback_requires_a_unique_current_checkpoint(self):
        feed = GPSFeed()
        feed.enter("drive_mine")
        feed.set_icon(2, {"type": 85, "style": 0, "position": (5, 6, 7)})
        self.assertIsNone(feed.road_checkpoint())
        feed.set_race({"position": (4, 5, 6), "next": (7, 8, 9)})
        self.assertEqual(feed.road_checkpoint(), (4, 5, 6))
        feed.set_checkpoint((3, 5, 6))
        self.assertIsNone(feed.road_checkpoint())
        feed.set_checkpoint((4, 5, 6))
        self.assertEqual(feed.road_checkpoint(), (4, 5, 6))
        feed.enter("return_final")
        self.assertIsNone(feed.road_checkpoint())
