"""RakSAMP fallback paths and live route observations exercised without a server."""
import math
import unittest
from unittest.mock import Mock

from story_gps import GPSFeed, LiveGPSDriver
from story_reference_routes import (AFTER_RIDE, REFERENCE, STYLING_ENTRANCE,
                                    marker_goal, steps, tracks)
from story_routes import RecordedRoute, routes
from test_story_routes import CAR, Client


def marker(xyz):
    return {"type": 85, "style": 0, "position": xyz}


class ReferenceRoutes(unittest.TestCase):
    def test_source_points_and_short_intermediate_steps(self):
        self.assertEqual(set(tracks()), set(REFERENCE.values()) | set(AFTER_RIDE.values()))
        self.assertEqual(sum(len(track["points"]) for track in tracks().values()), 456)
        for name, track in tracks().items():
            with self.subTest(name=name):
                path = steps(name)
                order = iter(path)
                self.assertTrue(all(p in order for p in track["points"]))
                limit = 10 if track["mode"] == "vehicle" else 4
                for a, b in zip(path, path[1:]):
                    self.assertLessEqual(math.dist(a, b), limit + 1e-6)

    def test_favors_dense_track_on_common_road_and_joins_alternative_at_bend(self):
        api = Client("drive_style.vehicle")
        route = RecordedRoute()
        route.tick(api, "drive_style", True, CAR)
        self.assertIsNone(route.reference)
        self.assertEqual(api.target, tuple(routes()[route.key]["points"][1]))

        api = Client("drive_style.vehicle")
        api.pos = (2346.943, -2592.782, 21.476)
        route = RecordedRoute()
        route.tick(api, "drive_style", True, CAR)
        self.assertEqual(route.reference, "styling")
        first = route.snapshot(api.pos)
        self.assertEqual(first["total"], len(steps("styling")))
        self.assertEqual(first["reference"], "styling")
        self.assertEqual(tuple(first["target"]), api.target)
        for _ in range(first["total"]):
            if route.finish:
                break
            self.assertLessEqual(math.dist(api.pos, api.target), 10)
            api.arrive()
            route.tick(api, "drive_style", True, CAR)
        self.assertEqual(route.finish, "wait")
        self.assertEqual(api.pos, tuple(tracks()["styling"]["points"][-1]))

    def test_garage_entrance_connector_and_live_pump(self):
        api = Client("drive_fuel.vehicle")
        api.pos = STYLING_ENTRANCE
        route = RecordedRoute()
        pump = marker((2241.5676, -1783.5953, 21.7563))
        expected = (*pump["position"][:2], tracks()["fuel"]["points"][-1][2])
        for _ in range(200):
            # Pin may disappear in transit as the station trigger activates.
            icons = {} if api.pos == expected else {5: pump}
            route.tick(api, "drive_fuel", True, CAR, icons=icons)
            if route.finish:
                break
            self.assertEqual(route.reference, "fuel")
            self.assertIsNotNone(api.target, route.status)
            self.assertLessEqual(math.dist(api.pos, api.target), 12)
            api.arrive()
        self.assertEqual(route.finish, "wait")
        self.assertEqual(api.pos, expected)
        self.assertEqual(route.snapshot(api.pos)["remaining"], 0)
        api.pos = (STYLING_ENTRANCE[0], STYLING_ENTRANCE[1] + 8, STYLING_ENTRANCE[2])
        self.assertFalse(RecordedRoute().tick(api, "drive_fuel", True, CAR))
        self.assertIsNone(api.target)

    def test_wrong_and_ambiguous_markers_are_ignored(self):
        anchor = tracks()["belt"]["points"][-1]
        valid = marker(anchor)
        for icons in ({}, {1: valid, 2: valid}, {1: dict(valid, style=1)}, {1: dict(valid, type=1)},
                      {1: marker([0, 0, 0])}, {1: marker((math.nan, 0, 0))}, {1: None}):
            self.assertIsNone(marker_goal("deliver_ore.walk", icons), icons)
        self.assertIsNone(marker_goal("return_first.walk", {1: marker(tracks()["farewell"]["points"][-1])}))

    def test_shifted_garage_pin_keeps_last_approach_local_and_stable(self):
        api = Client("drive_style.vehicle")
        api.pos = routes()["drive_style.vehicle"]["points"][-2]
        x, y, z = STYLING_ENTRANCE
        pin = (x - 11.8, y, z)
        route = RecordedRoute()
        for _ in range(3):
            route.tick(api, "drive_style", True, CAR, icons={0: marker(pin)})
            self.assertLessEqual(math.dist(api.pos, api.target), 20)
            if api.target == pin:
                break
            api.arrive()
        self.assertEqual(api.target, pin)
        api.arrive()
        route.tick(api, "drive_style", True, CAR, icons={0: marker((x, y, z))})
        self.assertIsNone(api.target)
        self.assertEqual(route.finish, "wait")
        self.assertEqual(route.snapshot(api.pos)["goal"], pin)

    def test_last_step_uses_live_icon_in_garage_and_mine(self):
        for key in ("drive_style.vehicle", "enter_mine.walk", "dig.walk", "deliver_ore.walk",
                    "quit_mine.walk", "return_final.walk"):
            with self.subTest(key=key):
                route = RecordedRoute()
                api = Client(key)
                x, y, z = tracks()[REFERENCE[key]]["points"][-1]
                goal = x + 1, y, STYLING_ENTRANCE[2] if key == "drive_style.vehicle" else z
                stage = "uniform" if key == "dig.walk" else key.split(".")[0]
                for _ in range(200):
                    route.tick(api, stage, True, CAR, hired=key == "dig.walk",
                               icons={0: marker(goal)} if api.pos != goal else {})
                    if route.finish:
                        break
                    self.assertIsNotNone(api.target, route.status)
                    api.arrive()
                self.assertEqual(api.pos, goal)
                self.assertEqual(route.finish, routes()[key]["finish"])


class RideOffers(unittest.TestCase):
    offer = dict(o=1, t=5, s=71, b=0, d=10, i="Хочешь пропустить поездку?", k="Да")
    locations = {"drive_mine": (2752.92, -1251.14, 32.78),
                 "return_final": (2715.13, 1899.55, 15.18)}

    def start(self, stage, *, near=True):
        self.time = 1
        route = RecordedRoute(lambda: self.time)
        api = Client(stage + ".vehicle")
        api.is_connected = lambda: True
        api.send_notification_response = Mock()
        if near:
            api.pos = self.locations[stage]
        route.tick(api, stage, True, CAR)
        self.assertIsNotNone(api.target)
        route.notification(self.offer, self.time)
        return route, api

    def test_both_offers_wait_for_position_and_driver_on_far_side(self):
        for stage in self.locations:
            with self.subTest(stage=stage):
                route, api = self.start(stage)
                route.tick(api, stage, True, CAR)
                self.assertEqual(api.stops, [1])
                self.assertIsNone(api.target)
                self.assertIsNone(route.snapshot(api.pos))
                route.notification(self.offer, self.time)
                route.tick(api, stage, True, CAR)
                self.assertIsNone(api.target)
                after = AFTER_RIDE[route.key]
                api.pos = steps(after)[0]
                api.sync = "onfoot"
                route.tick(api, stage, True, CAR)
                api.sync = "vehicle"
                route.tick(api, stage, False, CAR)
                route.tick(api, stage, True, (99, 1))
                self.assertIsNone(api.target)
                for _ in range(len(steps(after)) + 1):
                    route.tick(api, stage, True, CAR)
                    if route.finish:
                        break
                    self.assertEqual(route.reference, after)
                    self.assertLessEqual(math.dist(api.pos, api.target), 10)
                    api.arrive()
                self.assertEqual(route.finish, routes()[route.key]["finish"])
                self.assertEqual(api.pos, tuple(steps(after)[-1]))
                api.send_notification_response.assert_called_once_with(notification_type=5, notification_s=71, button=0)

    def test_async_stop_and_confirmation_timeout(self):
        route, api = self.start("drive_mine")
        api.StopMoveToCoord = Mock(return_value=True)
        for _ in range(2):
            route.tick(api, "drive_mine", True, CAR)
        api.StopMoveToCoord.assert_called_once_with(movement_id=1)
        api.send_notification_response.assert_not_called()
        api.target = None
        route.tick(api, "drive_mine", True, CAR)
        self.time += 15
        route.tick(api, "drive_mine", True, CAR)
        self.assertTrue(route.failed)
        self.assertIsNone(api.target)
        self.assertIn("15", route.status)
        api.send_notification_response.assert_called_once()

    def test_without_offer_reference_legs_rejoin_the_continuous_road(self):
        for stage, pos in (("drive_mine", (2806.01, -1822.71, 29.28)),
                           ("return_final", (2391.1, 1899.46, 14.98))):
            with self.subTest(stage=stage):
                key = stage + ".vehicle"
                api = Client(key)
                api.pos = pos
                route = RecordedRoute()
                leg = routes()[key]
                for _ in range(len(leg["points"]) + len(steps(REFERENCE[key])) + 1):
                    route.tick(api, stage, True, CAR)
                    self.assertEqual(route.reference, REFERENCE[key])
                    if route.finish:
                        break
                    self.assertIsNotNone(api.target, route.status)
                    self.assertLessEqual(math.dist(api.pos, api.target), 11)
                    api.arrive()
                self.assertEqual(route.finish, leg["finish"])
                self.assertEqual(api.pos, tuple(leg["points"][-1]))

    def test_rejected_stop_or_answer_disables_retry(self):
        for failure in ("stop", "answer"):
            route, api = self.start("drive_mine")
            if failure == "stop":
                api.StopMoveToCoord = Mock(return_value=False)
            else:
                api.send_notification_response.return_value = False
            route.tick(api, "drive_mine", True, CAR)
            route.notification(self.offer, self.time)
            route.tick(api, "drive_mine", True, CAR)
            self.assertTrue(route.failed)
            self.assertEqual(api.send_notification_response.call_count, int(failure == "answer"))

    def test_never_skip_on_wrong_stage_or_unverified_offer(self):
        for change in ({"k": "Нет"}, {"o": 0}, {"s": False}, {"price": 1},
                       {"b": -1}, {"i": "Прекратить обучение?"}, {"d": 0}):
            route, api = self.start("drive_mine")
            route.notification(dict(self.offer, **change), self.time)
            route.tick(api, "drive_mine", True, CAR)
            api.send_notification_response.assert_not_called()
            self.assertFalse(api.stops)
        for stage in ("drive_fuel", "drive_mine", "return_final"):
            route, api = self.start(stage, near=False)
            route.tick(api, stage, True, CAR)
            api.send_notification_response.assert_not_called()
            self.assertFalse(api.stops)

    def test_expired_replaced_or_unowned_offer(self):
        for mode in ("expired", "closed", "other_movement", "lost_control"):
            with self.subTest(mode=mode):
                route, api = self.start("return_final")
                if mode == "expired":
                    route.notification(dict(self.offer, d=1), self.time)
                    self.time += 1
                elif mode == "closed":
                    route.notification({"c": 1}, self.time)
                elif mode == "other_movement":
                    api.target = (0, 0, 0)
                route.tick(api, "return_final", True, CAR, current=lambda: mode != "lost_control")
                api.send_notification_response.assert_not_called()
                self.assertFalse(api.stops)

    def test_close_during_stop_does_not_answer_old_button(self):
        route, api = self.start("return_final")
        def stop(movement_id):
            api.target = None
            route.notification({"c": 1}, self.time)
            return True
        api.StopMoveToCoord = stop
        route.tick(api, "return_final", True, CAR)
        api.send_notification_response.assert_not_called()
        self.assertIsNone(api.target)
        route.tick(api, "return_final", True, CAR)
        self.assertIsNotNone(api.target)


class OrdinaryCheckpoints(unittest.TestCase):
    def setUp(self):
        self.api = Client("drive_fuel.vehicle")
        self.api.pos = (0, 0, 10)
        self.feed = GPSFeed()
        self.feed.enter("drive_fuel")
        self.gps = LiveGPSDriver()

    def tick(self):
        self.gps.tick(self.api, "drive_fuel", self.api.pos, True, self.feed.snapshot())

    def test_ordinary_checkpoints_are_current_task_only_and_once_per_point(self):
        self.feed.set_icon(8, marker((10, 0, 10)))
        self.tick()
        self.assertIsNone(self.api.target)
        for x in (10, 20):
            self.feed.set_checkpoint((x, 0, 10, 2))
            self.tick()
            self.tick()
            self.assertEqual(self.api.target, (x, 0, 10))
            self.api.arrive()
            self.tick()
        self.feed.set_checkpoint((10, 0, 10, 2))
        self.tick()
        self.assertEqual(len(self.api.moves), 2)
        self.assertIsNone(self.api.target)
        self.feed.enter("leave_fuel")
        self.assertIsNone(self.feed.snapshot()["checkpoint"])

    def test_conflicting_race_and_normal_checkpoint_pause_until_resolved(self):
        self.feed.set_checkpoint((10, 0, 10, 2))
        self.feed.set_race({"position": (20, 0, 10), "next": (25, 0, 10)})
        self.tick()
        self.assertIsNone(self.api.target)
        self.feed.set_checkpoint(None)
        self.tick()
        self.assertEqual(self.api.target, (20, 0, 10))

    def test_distant_and_wrong_floor_pins_do_not_block_a_later_local_step(self):
        for xyz in ((41, 0, 10), (10, 0, 15)):
            self.feed.set_checkpoint(xyz)
            self.tick()
            self.assertIsNone(self.api.target)
        self.feed.set_checkpoint((36, 0, 10))
        self.tick()
        self.assertEqual(self.api.target, (36, 0, 10))
