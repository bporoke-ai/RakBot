"""Recorded route, call and transfer cases using the RakBot worker interface."""
import math
import unittest
from unittest.mock import Mock, patch

from story_actions import StoryActions, dialog_choice
from story_drive import (CALL_GATE_INDEX, DEPARTURE_LIMIT, DRIVE_KEYS, LANDINGS, RIDE_STOPS, MINE_CALL_INDEX,
                         POINTS, VIDEO_SECONDS, SlavaDrive, ride_offer)
from story_gps import DRIVE_PATHS
from story_guard import MILESTONES, OPTIONAL_TASKS, StoryGuard
from story_interfaces import StoryMenus
from story_log import format_story_log
from story_styling import GARAGE
from story_transport import StoryTransport


OFFER = dict(o=1, t=5, s=71, b=0, d=10, i="Хочешь пропустить поездку?", k="Да")


class Interfaces:
    INVENTORY, CASES, REWARD, SHOP_FOOD = 33, 73, 74, 3
    CALL_NOTIFICATION, NOTIFICATION, DIALOG_NPC = 65, 13, 114


class Car:
    def __init__(self, pos):
        self.pos = pos
        self.interior = 0
        self.seat = {"vehicle_id": 17, "seat_id": 0}
        self.sync = "vehicle"
        self.moves = []
        self.target = None
        self.stops = []
        self.connected = True
        self.send_notification_response = Mock()
        self.setbotvehicle = Mock(return_value=True)
        self.vehicles = {}
        self.session = Mock()
        self.session.players.bot.get_velocity.return_value = (0, 0, 0)

    def is_connected(self):
        return self.connected

    def getbotposition(self):
        return self.pos

    def getbotvehicle(self):
        return self.seat

    def getbotsyncstate(self):
        return self.sync

    def getbotinterior(self):
        return self.interior

    def getbottargetposition(self):
        return self.target

    def getvehicle(self, key):
        return self.vehicles.get(key)

    def getallvehicles(self):
        return self.vehicles

    def MoveToCoord(self, *xyz, mode, stop_on_dialog, completion_distance=None, **options):
        assert self.target is None and stop_on_dialog
        assert mode == ("walk" if self.sync == "onfoot" else "vehicle")
        self.target = xyz
        self.moves.append((xyz, completion_distance))
        return len(self.moves)

    def StopMoveToCoord(self, movement_id):
        self.stops.append(movement_id)
        if movement_id != len(self.moves):
            return False
        self.target = None
        return True

    def arrive(self):
        assert self.target
        self.pos, self.target = self.target, None


class DriveTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.transport = StoryTransport()
        self.transport.car = (17, 1)
        self.drive = SlavaDrive(clock=lambda: self.now)
        self.api = Car(POINTS["first_shop"][0])

    def tick(self, stage="drive_shop", ready=True, **kw):
        return self.drive.tick(self.api, stage, ready, self.transport.driving_assigned(self.api), **kw)

    def test_exact_recorded_points_and_completion_radii(self):
        sizes = {"first_shop": 26, "styling": 32, "fuel": 77, "pull_out": 3, "arzamas": 59,
                 "mine_road": 392, "home_road": 85, "home_park": 26}
        self.assertEqual({k: len(v) for k, v in POINTS.items()}, sizes)
        self.assertEqual([k for names in DRIVE_PATHS.values() for k in names], list(POINTS))
        for stage, keys in DRIVE_PATHS.items():
            for key in keys:
                with self.subTest(key=key):
                    path = POINTS[key]
                    self.api = Car(path[0])
                    for i, expected in enumerate(path[1:], 1):
                        self.assertTrue(self.tick(stage, answered=True))
                        if key == "mine_road" and i == RIDE_STOPS[key] + 1:
                            self.assertIsNone(self.api.target)
                            self.now += 2
                            self.tick(stage)
                        self.assertEqual(self.api.target, expected, (self.drive.status, i))
                        self.assertEqual(self.drive.snapshot(self.api.pos)["index"], i + 1)
                        self.assertEqual(self.drive.snapshot(self.api.pos)["total"], len(path))
                        if key in VIDEO_SECONDS:
                            radius = 0.1
                        elif key in ("first_shop", "styling"):
                            radius = 0.5 if key == "styling" and i == len(path)-1 else 1.5
                        else:
                            radius = (0.25 if i == len(path)-1 and key in
                                      ("fuel", "pull_out", "home_park") else 1.2)
                        self.assertEqual(self.api.moves[-1], (expected, radius))
                        self.tick(stage, answered=True)
                        self.assertEqual(len(self.api.moves), i)
                        self.api.arrive()
                    self.tick(stage, answered=True)
                    self.assertEqual(self.drive.index, len(path))
                    self.assertIsNone(self.api.target)
                    self.assertFalse(self.drive.failed)

    def test_first_call_waits_at_point_22_then_continues(self):
        for _ in range(CALL_GATE_INDEX):
            self.tick()
            self.api.arrive()
        for _ in range(3):
            self.tick()
            self.assertIsNone(self.api.target)
            self.assertIn("звонка", self.drive.status)
        self.assertEqual(self.api.pos, (2237.89, -2093.1, 21.04))
        self.tick(answered=True)
        self.assertEqual(self.api.target, POINTS["first_shop"][22])

    def test_completed_line_holds_next_dispatch_without_interrupting_current_target(self):
        self.tick(answered=True)
        self.tick(answered=True, awaiting_hud=True)
        self.assertFalse(self.api.stops)
        self.api.arrive()
        self.tick(answered=True, awaiting_hud=True)
        self.assertIsNone(self.api.target)
        self.tick(answered=True)
        self.assertEqual(self.api.target, POINTS["first_shop"][2])
        self.assertEqual(len(self.api.moves), 2)

    def test_pause_resume_and_task_cancellation(self):
        self.tick()
        target = self.api.target
        self.tick(ready=False)
        self.tick(ready=False)
        self.assertEqual(self.api.stops, [1])
        self.assertEqual(self.drive.snapshot(self.api.pos)["target"], target)
        self.tick(answered=True)
        self.assertEqual(self.api.target, target)
        self.tick(None, False)
        self.assertEqual(self.api.stops, [1, 2])
        self.assertIsNone(self.drive.snapshot(self.api.pos))

    def test_first_routes_cannot_start_from_an_arbitrary_bend(self):
        for stage, key in (("drive_shop", "first_shop"), ("drive_style", "styling")):
            self.api.pos = POINTS[key][-3]
            self.tick(stage, checkpoint=POINTS[key][-2])
            self.assertTrue(self.drive.failed)
            self.assertFalse(self.api.moves)

    def test_stalled_leg_and_interruption_never_skip_a_bend(self):
        for stalled in (True, False):
            with self.subTest(stalled=stalled):
                self.setUp()
                self.tick()
                if stalled:
                    self.now = 7
                else:
                    self.api.target = None
                self.tick()
                self.tick()
                self.assertTrue(self.drive.failed)
                self.assertEqual(len(self.api.moves), 1)
                self.assertEqual(self.api.stops, [1] if stalled else [])

    def test_large_position_correction_during_pause_cannot_restart_a_distant_leg(self):
        self.tick()
        self.tick(ready=False)
        self.api.pos = POINTS["first_shop"][9]
        self.tick()
        self.assertTrue(self.drive.failed)
        self.assertIsNone(self.api.target)

    def test_foreign_driver_passenger_freeze_invalid_position_and_interior(self):
        for key, seat in ((18, 0), (17, 1), (17, False)):
            self.api.seat = dict(vehicle_id=key, seat_id=seat)
            self.tick()
        self.api.seat = dict(vehicle_id=17, seat_id=0)
        self.api.interior = 1
        self.tick()
        self.api.interior = 0
        self.tick(ready=False)
        self.api.pos = (1, float("nan"), 3)
        self.tick()
        self.assertFalse(self.api.moves)
        self.api.pos = POINTS["first_shop"][0]
        self.tick()
        self.api.sync = "passenger"
        self.tick()
        self.assertIsNone(self.api.target)
        self.assertEqual(self.api.stops, [1])

    def test_garage_marker_remains_fixed_during_last_command(self):
        self.api.pos = POINTS["styling"][0]
        for _ in POINTS["styling"][1:-1]:
            self.tick("drive_style")
            self.api.arrive()
        self.tick("drive_style", parking=GARAGE)
        moved = (GARAGE[0]+2, *GARAGE[1:])
        self.tick("drive_style", parking=moved)
        self.assertEqual(self.drive.goal, GARAGE)
        self.assertEqual(self.api.target, GARAGE)
        self.api.arrive()
        self.tick("drive_style")
        self.assertEqual(self.drive.finish, "wait")
        self.assertIsNone(self.api.target)

    def test_garage_to_fuel_connector_and_dynamic_last_meter(self):
        self.api.pos = GARAGE
        self.tick("drive_fuel")
        self.assertEqual(self.api.target, POINTS["fuel"][0])
        last = (2241.5676, -1783.5953, 21.7)
        for _ in POINTS["fuel"][:-1]:
            self.api.arrive()
            self.tick("drive_fuel", icons={7: last})
        self.assertEqual(self.api.moves[-1], ((*last[:2], 20.94), 0.25))
        self.api.arrive()
        self.tick("drive_fuel")  # The icon can disappear at the trigger.
        self.assertEqual(self.drive.finish, "wait")
        self.assertIsNone(self.api.target)

    def test_ambiguous_marker_does_not_change_fuel_stop(self):
        self.api.pos = POINTS["fuel"][-2]
        stop = POINTS["fuel"][-1]
        self.tick("drive_fuel", icons={1: stop, 2: (stop[0]+1, *stop[1:])})
        self.assertEqual(self.api.target, stop)

    def test_resume_on_later_road_uses_the_forward_segment(self):
        a, b = POINTS["arzamas"][14:16]
        self.api.pos = tuple(0.7*x + 0.3*y for x, y in zip(a, b))
        self.tick("drive_arzamas", checkpoint=POINTS["arzamas"][-1])
        self.assertEqual(self.api.target, b)

    def test_departure_requires_call_and_driver_then_waits_for_the_road_task(self):
        path = POINTS["arzamas"]
        self.api.pos = POINTS["pull_out"][-1]
        self.tick("enter_second_car")
        self.api.seat["seat_id"] = 1
        self.tick("enter_second_car", departing=True)
        self.api.seat["seat_id"] = 0
        self.tick("enter_second_car", departing=True, current=lambda: False)
        self.assertFalse(self.api.moves)
        for expected in path[1:DEPARTURE_LIMIT]:
            self.tick("enter_second_car", departing=True)
            self.assertEqual(self.api.target, expected)
            self.api.arrive()
        self.tick("enter_second_car", departing=True)
        self.assertIsNone(self.api.target)
        self.assertEqual(self.api.pos, (2345.02, -1760.3, 22.96))
        self.tick("drive_arzamas")
        self.assertEqual(self.api.target, path[DEPARTURE_LIMIT])

    def test_shifted_station_start_and_task_change_keep_reversing(self):
        # Already part-way along the reverse manoeuvre, keep the same target
        # when the new caption arrives.
        self.api.pos = (2201.84, -1786.58, 20.98)
        self.tick("enter_second_car", departing=True)
        self.assertEqual(self.api.target, (2203.06, -1786.71, 20.97))
        self.tick("drive_arzamas")
        self.assertFalse(self.api.stops)
        self.assertEqual(self.api.target, (2203.06, -1786.71, 20.97))
        self.api.arrive()
        self.tick("drive_arzamas")
        self.assertEqual(self.api.target, (2204.45, -1787.86, 20.96))

    def test_second_shop_call_has_one_answer_and_a_half_second_before_motion(self):
        menus = StoryMenus()
        menus.enter("enter_second_car")
        call = dict(o=1, t=8, h="Дядя Слава", b="Ответить", s="Нажмите 'Ответить' для ответа на звонок дяди Славы.")
        with patch("time.monotonic", return_value=0) as now:
            menus.receive(65, call, Interfaces)
            now.return_value = 2.56
            menus.receive(65, call, Interfaces)
            self.assertIsNone(menus.next_prompt(0))
            now.return_value = 2.57
            answer = menus.next_prompt(0)
            menus.start_prompt(answer)
            menus.sent_prompt(answer)
            menus.receive(65, call, Interfaces)
            self.assertIsNone(menus.next_prompt(0))
            menus.receive(114, dict(o=1, t="Дядя Слава: Алло! Слушай, а как у тебя с деньгами?", d=7), Interfaces)
            now.return_value = 3.06
            self.assertFalse(menus.departing)
            self.assertIsNotNone(menus.trip_wait())
            now.return_value = 3.07
            self.assertTrue(menus.departing)
            self.assertIsNone(menus.trip_wait())
            now.return_value = 9.58
            self.assertEqual(menus.next_prompt(0).kind, "line")
            menus.enter("drive_arzamas")
            self.assertFalse(menus.departing)

    def test_delayed_mine_call_waits_at_pin_and_continues_during_dialogue(self):
        path = POINTS["arzamas"]
        self.api.pos = path[MINE_CALL_INDEX-1]
        self.tick("drive_arzamas")
        self.api.arrive()
        self.assertEqual(self.api.pos, (2762.12, -1756.61, 26.29))
        menus = StoryMenus()
        menus.enter("drive_arzamas")
        for _ in range(3):
            self.tick("drive_arzamas", checkpoint=path[-1])
            self.assertIsNone(self.api.target)
            self.assertIn("жду звонка", self.drive.status)
        call = dict(o=1, t=9, h="Дядя Слава", b="Ответить", s="Звонок дяди Славы")
        menus.receive(65, call, Interfaces)
        answer = menus.next_prompt(0)
        menus.start_prompt(answer)
        menus.sent_prompt(answer)
        menus.receive(65, call, Interfaces)
        self.assertIsNone(menus.next_prompt(0))
        menus.receive(114, dict(o=1, t="Дядя Слава: Алло! Там на шахте мой приятель работает.", d=4),
                      Interfaces)
        self.assertIn("line", menus.prompts)
        self.assertIsNone(menus.trip_wait())
        self.tick("drive_arzamas", answered=menus.slava_answered)
        self.assertEqual(self.api.target, path[MINE_CALL_INDEX+1])

    def test_video_path_is_continuous_through_tunnel_and_mine_gate(self):
        self.assertEqual(POINTS["arzamas"][-1], POINTS["mine_road"][0])
        self.assertEqual(VIDEO_SECONDS["arzamas"][-1], VIDEO_SECONDS["mine_road"][0])
        self.assertEqual(POINTS["mine_road"][-1], (2384.67, 1664.44, 12.94))
        self.assertEqual(DRIVE_KEYS["arzamas"][1:4], (32, 32, 32))
        self.assertEqual(DRIVE_KEYS["mine_road"][-1], 32)
        for key in ("arzamas", "mine_road"):
            times = VIDEO_SECONDS[key]
            self.assertEqual(len(times), len(POINTS[key]))
            self.assertTrue(set(DRIVE_KEYS[key]) <= {0, 8, 32, 128})
            for i, (a, b) in enumerate(zip(POINTS[key], POINTS[key][1:])):
                dt = times[i+1] - times[i]
                self.assertGreaterEqual(dt, 0.199)
                self.assertLessEqual(dt, 0.801)
                self.assertLess(math.dist(a, b), 26)
                self.assertLess(math.dist(a, b) / dt, 50)
        road = POINTS["mine_road"]
        for anchor in ((2827.06, -90.11, 22.88), (2910.59, 412.98, 26.43),
                       (2698.17, 1124.32, 18.7), (2418.38, 1671.74, 13.14)):
            self.assertIn(anchor, road)

    def test_mine_parking_finishes_braking_after_early_task_change(self):
        road = POINTS["mine_road"]
        self.api.pos = road[-3]
        self.tick("drive_mine")
        self.api.arrive()
        self.tick("enter_mine")
        self.assertEqual(self.api.target, road[-1])
        self.api.arrive()
        self.tick("enter_mine")
        self.assertFalse(self.tick("enter_mine"))
        self.assertFalse(self.api.stops)

    def test_early_hud_change_finishes_the_ramp_before_mine_road(self):
        self.api.pos = POINTS["arzamas"][-3]
        self.tick("drive_arzamas", answered=True)
        self.tick("drive_mine")
        self.assertEqual(self.api.target, POINTS["arzamas"][-2])
        self.api.arrive()
        self.tick("drive_mine")
        self.assertEqual(self.api.target, POINTS["arzamas"][-1])
        self.api.arrive()
        self.tick("drive_mine")
        self.tick("drive_mine")
        self.assertEqual(self.api.target, POINTS["mine_road"][1])
        self.assertFalse(self.api.stops)

    def test_mine_task_rejoins_station_road_without_previous_route_state(self):
        self.api.pos = (2265.53, -1760.67, 21.03)
        # A nearby checkpoint behind the car must not take it back to the station.
        self.tick("drive_mine", checkpoint=POINTS["arzamas"][17])
        self.assertEqual(self.api.target, (2272.13, -1760.81, 21.03))
        self.assertEqual(self.drive.snapshot(self.api.pos)["index"], 19)
        self.tick("drive_mine")
        self.assertFalse(self.api.stops)
        self.assertEqual(len(self.api.moves), 1)

    def test_change_to_mine_task_cancels_engine_target_mid_segment(self):
        self.api.pos = POINTS["arzamas"][17]
        self.tick("drive_arzamas")
        self.api.pos = (2265.53, -1760.67, 21.03)
        self.api.target = None
        self.tick("drive_mine")
        self.assertFalse(self.drive.failed)
        self.assertEqual(self.api.target, POINTS["arzamas"][18])
        self.api.arrive()
        self.tick("drive_mine")
        self.assertEqual(self.api.target, POINTS["arzamas"][19])

    def test_mine_task_already_active_after_turn_does_not_wait_for_old_call(self):
        path = POINTS["arzamas"]
        self.api.pos = path[MINE_CALL_INDEX + 4]
        self.tick("drive_mine")
        self.assertEqual(self.api.target, path[MINE_CALL_INDEX + 5])

    def test_interrupted_mine_drive_resumes_same_point_before_advancing(self):
        road = POINTS["arzamas"]
        self.api.pos = road[21]
        self.tick("drive_mine")
        self.assertEqual(self.api.target, (2326.99, -1760.68, 21.11))
        self.api.pos = (2322.85, -1760.77, 21.08)
        self.api.target = None
        self.tick("drive_mine", checkpoint=POINTS["mine_road"][0])
        self.assertFalse(self.drive.failed)
        self.assertEqual(self.drive.index, 22)
        self.assertEqual(self.api.target, road[22])
        self.assertEqual(self.api.moves, [(road[22], 0.1)] * 2)
        self.api.arrive()
        self.tick("drive_mine")
        self.assertEqual(self.api.target, road[23])

    def test_arrival_between_position_and_target_reads_does_not_repeat_point(self):
        road = POINTS["arzamas"]
        self.api.pos = road[21]
        self.tick("drive_mine")
        self.api.pos = (2322.85, -1760.77, 21.08)
        with patch.object(self.api, "getbottargetposition", side_effect=self.api.arrive):
            self.tick("drive_mine")
        self.assertFalse(self.drive.failed)
        self.assertEqual(self.api.moves, [(road[22], 0.1), (road[23], 0.1)])

    def test_progress_restores_retries_on_every_leg_to_the_mine(self):
        road = POINTS["arzamas"] + POINTS["mine_road"][1:]
        self.api.pos = road[0]
        for start, end in zip(road, road[1:]):
            self.tick("drive_mine")
            if start == POINTS["mine_road"][RIDE_STOPS["mine_road"]]:
                self.now += 2
                self.tick("drive_mine")
            self.assertEqual(self.api.target, end)
            midpoint = tuple((a + b) / 2 for a, b in zip(start, end))
            for stop in (start, start, midpoint):
                self.api.pos, self.api.target = stop, None
                self.tick("drive_mine")
                self.assertEqual(self.api.target, end, self.drive.status)
            self.api.arrive()
        self.tick("drive_mine")
        self.assertEqual(self.drive.finish, "wait")
        self.assertIsNone(self.api.target)

    def test_short_stops_are_bounded_per_point_on_both_mine_legs(self):
        for key in ("arzamas", "mine_road"):
            with self.subTest(key=key):
                self.setUp()
                path = POINTS[key]
                self.api.pos = path[21]
                self.tick("drive_mine")
                for index in (22, 23):
                    for _ in range(2):
                        self.api.target = None
                        self.tick("drive_mine")
                        self.assertEqual(self.api.target, path[index])
                    if index == 22:
                        self.api.arrive()
                        self.tick("drive_mine")
                self.api.target = None
                self.tick("drive_mine")
                self.tick("drive_mine")
                self.assertTrue(self.drive.failed)
                self.assertIsNone(self.api.target)
                self.assertEqual(len(self.api.moves), 6)
                self.assertIn("24", self.drive.status)

    def test_lost_target_after_position_transfer_does_not_pull_car_back(self):
        self.api.pos = POINTS["arzamas"][21]
        self.tick("drive_mine")
        self.api.pos = (2322.85, -1772.77, 21.08)
        self.api.target = None
        self.tick("drive_mine")
        self.assertTrue(self.drive.failed)
        self.assertIsNone(self.api.target)
        self.assertEqual(len(self.api.moves), 1)

    def test_interrupted_leg_keeps_no_progress_deadline(self):
        self.api.pos = POINTS["arzamas"][21]
        self.tick("drive_mine")
        self.now = 5
        self.api.target = None
        self.tick("drive_mine")
        self.assertEqual(len(self.api.moves), 2)
        self.now = 6.1
        self.tick("drive_mine")
        self.assertTrue(self.drive.failed)
        self.assertEqual(self.api.stops, [2])

    def test_interrupted_leg_rechecks_control_before_resuming(self):
        self.api.pos = POINTS["arzamas"][21]
        self.tick("drive_mine")
        self.api.pos = (2322.85, -1760.77, 21.08)
        self.api.target = None
        self.tick("drive_mine", current=Mock(side_effect=[True, False]))
        self.assertIsNone(self.api.target)
        self.assertFalse(self.drive.failed)
        self.tick("drive_mine", ready=False)
        self.assertEqual(len(self.api.moves), 1)
        self.tick("drive_mine")
        self.assertEqual(self.api.target, POINTS["arzamas"][22])

    def test_position_reset_during_point_55_rejoins_before_timeout(self):
        road = POINTS["arzamas"]
        self.api.pos = road[53]
        self.tick("drive_mine")
        self.assertEqual(self.api.target, road[54])
        self.api.pos = (2310.70, -1761.04, 21.03)
        self.now = 0.1
        self.tick("drive_mine", checkpoint=road[54])
        self.assertEqual(self.api.stops, [1])
        self.assertEqual(self.api.target, road[21])
        route = self.drive.snapshot(self.api.pos)
        self.assertEqual(route["index"], 22)
        log = format_story_log(1, {"online": True}, {"story_route": route}, True)
        self.assertIn("точка 55", log)
        self.assertIn("2310.70, -1761.04, 21.03", log)
        self.assertIn(f"точка 22/{len(road)}", log)
        self.api.arrive()
        self.tick("drive_mine")
        self.assertEqual(self.api.target, road[22])

    def test_correction_after_one_old_sync_or_pause_rejoins_both_mine_legs(self):
        for state in ("active", "cleared", "paused"):
            with self.subTest(state=state):
                self.setUp()
                self.api.pos = POINTS["mine_road"][53]
                self.tick("drive_mine")
                if state == "paused":
                    self.tick("drive_mine", ready=False)
                elif state == "cleared":
                    self.api.target = None
                self.api.pos = (2316.705, -1761.169, 21.094)
                self.now = 6.1
                self.tick("drive_mine")
                self.assertFalse(self.drive.failed)
                self.assertEqual(self.api.stops, [] if state == "cleared" else [1])
                self.assertEqual(self.api.target, POINTS["arzamas"][22])
                self.api.pos = POINTS["mine_road"][19]
                self.tick("drive_mine")
                self.assertEqual(self.api.target, POINTS["mine_road"][20])

    def test_displaced_below_road_waits_for_a_valid_position_without_using_old_goal(self):
        road = POINTS["arzamas"]
        self.api.pos = road[53]
        self.tick("drive_mine")
        self.api.pos = (2490.86, -1764.92, 22.96)
        self.now = 6.1
        self.tick("drive_mine")
        self.assertEqual(self.api.stops, [1])
        self.assertIsNone(self.api.target)
        self.assertFalse(self.drive.failed)
        self.assertIsNone(self.drive.snapshot(self.api.pos))
        self.api.pos = road[32]
        self.tick("drive_mine")
        self.assertEqual(self.api.target, road[33])

    def test_rejoin_respects_other_movement_and_control_changes(self):
        road = POINTS["arzamas"]
        self.api.pos = road[53]
        self.tick("drive_mine")
        self.api.pos = road[21]
        self.api.target = road[20]
        self.tick("drive_mine")
        self.assertFalse(self.api.stops)
        self.assertEqual(self.api.target, road[20])
        self.api.target = None
        self.tick("drive_mine", ready=False)
        self.assertIsNone(self.api.target)
        self.tick("drive_mine")
        self.assertEqual(self.api.target, road[22])
        self.api.pos = road[53]
        self.tick("drive_mine", current=Mock(side_effect=[True, False]))
        self.assertIsNone(self.api.target)
        self.assertEqual(self.api.stops, [2])

    def test_stationary_active_mine_command_retries_before_the_original_deadline(self):
        road = POINTS["arzamas"]
        self.api.pos = road[53]
        self.tick("drive_mine")
        for when, attempts in ((1.9, 1), (2.1, 2), (3.9, 2), (4.1, 3), (5.9, 3)):
            self.now = when
            self.tick("drive_mine")
            self.assertEqual(self.api.moves, [(road[54], 0.1)] * attempts)
            self.assertFalse(self.drive.failed)
        self.now = 6.1
        self.tick("drive_mine")
        self.assertTrue(self.drive.failed)
        self.assertEqual(self.api.stops, [1, 2, 3])
        self.assertIsNone(self.api.target)

    def test_stationary_target_resumes_after_one_retry(self):
        road = POINTS["mine_road"]
        self.api.pos = road[53]
        self.tick("drive_mine")
        self.now = 2.1
        self.tick("drive_mine")
        self.assertEqual(self.api.stops, [1])
        self.assertEqual(self.api.target, road[54])
        self.api.arrive()
        self.tick("drive_mine")
        self.assertEqual(self.api.target, road[55])

    def test_mine_rejoin_requires_a_local_road_and_confirmed_driver(self):
        self.api.pos = (2265.53, -1760.67, 21.03)
        self.api.seat["seat_id"] = 1
        self.tick("drive_mine")
        self.api.seat["seat_id"] = 0
        self.tick("drive_mine", ready=False)
        self.tick("drive_mine", current=lambda: False)
        self.api.pos = (2265.53, -1770.67, 21.03)
        self.tick("drive_mine", checkpoint=POINTS["mine_road"][0])
        self.assertFalse(self.api.moves)
        self.assertIsNone(self.drive.key)
        self.api.pos = POINTS["mine_road"][0]
        self.tick("drive_mine")
        self.assertEqual(self.api.target, POINTS["mine_road"][1])

    def test_fresh_checkpoint_only_off_route_and_within_40_m(self):
        self.api.pos = (0, 0, 20)
        for target in ((41, 0, 20), (1, 1, 25), None):
            self.tick("drive_fuel", checkpoint=target)
        self.assertFalse(self.api.moves)
        self.tick("drive_fuel", checkpoint=(20, 0, 20))
        self.api.arrive()
        self.tick("drive_fuel", checkpoint=(20, 0, 20))
        self.assertEqual(self.api.moves, [((20, 0, 20), 1.5)])

    def test_live_checkpoint_finishes_before_rejoining_recorded_road(self):
        start = POINTS["pull_out"][0]
        self.api.pos = (start[0]+20, *start[1:])
        self.tick("leave_fuel", checkpoint=start)
        self.api.pos = (start[0]+4, *start[1:])
        self.tick("leave_fuel")
        self.assertEqual(self.api.target, start)
        self.api.arrive()
        self.tick("leave_fuel")
        self.assertEqual(self.api.target, POINTS["pull_out"][1])
        self.assertFalse(self.api.stops)


class TransferTests(unittest.TestCase):
    def begin(self, key="home_road", offset=0):
        self.now = 1
        self.api = Car(POINTS[key][RIDE_STOPS[key] + offset])
        self.drive = SlavaDrive(clock=lambda: self.now)
        self.stage = "drive_mine" if key == "mine_road" else "return_final"
        self.offer = ride_offer(OFFER, self.now)

    def tick(self, offer=None, ready=True, driver=True, current=lambda: True):
        return self.drive.tick(self.api, self.stage, ready, driver, offer=offer, current=current)

    def test_exact_offer_with_no_pricing_or_quest_skip(self):
        for change in ({"t": 7}, {"s": 72}, {"b": 1}, {"k": "Нет"}, {"o": 0}, {"s": False}, {"price": 0}, {"price": 1}, {"b": -1},
                       {"i": "Пропустить задание?"}, {"d": 0}, {"d": 61}, {"t": 256}, {"cost": 1},
                       {"b": 256}, {"s": 2**31}, {"k": "Купить"}, {"c": 1}, {"o": True}):
            self.assertIsNone(ride_offer({**OFFER, **change}, 1), change)
        self.assertEqual(ride_offer(OFFER, 1), (11, 71, 0))

    def test_both_offers_finish_braking_then_require_one_second_at_rest(self):
        for key, (after, landing) in LANDINGS.items():
            with self.subTest(key=key):
                self.begin(key, -3)
                for i in range(RIDE_STOPS[key] - 2, RIDE_STOPS[key] + 1):
                    self.tick(self.offer)
                    self.assertEqual(self.api.target, POINTS[key][i])
                    self.assertEqual(self.drive.motion["movement_keys_mode"], "always:32")
                    self.now += 0.5
                    self.tick(self.offer)
                    self.api.session.send_json.assert_not_called()
                    self.api.arrive()
                self.tick(self.offer)
                self.now += 0.99
                self.tick(self.offer)
                self.api.session.send_json.assert_not_called()
                self.assertIsNone(self.api.target)
                self.now += 0.02
                self.tick(self.offer)
                self.api.session.send_json.assert_called_once_with(
                    13, {"b": 0, "s": 71, "t": 0}, packet_name="interface_notification_response")
                self.api.send_notification_response.assert_not_called()
                self.tick(ride_offer(OFFER, self.now))
                self.api.pos = POINTS[after][landing]
                self.assertTrue(self.tick(driver=False))
                self.tick(ready=False)
                self.api.interior = 1
                self.tick()
                self.assertIsNone(self.api.target)
                self.api.interior = 0
                self.tick()
                if key == "mine_road":
                    self.now += 2.99
                    self.tick()
                    self.assertIsNone(self.api.target)
                    self.now += 0.02
                    self.tick()
                self.assertEqual(self.drive.key, after)
                self.assertEqual(self.api.target, POINTS[after][landing+1])
                self.api.session.send_json.assert_called_once()

    def accept_mine_transfer(self):
        self.begin("mine_road")
        self.tick(self.offer)
        self.now += 1
        self.tick(self.offer)
        self.api.session.send_json.assert_called_once()
        return POINTS["mine_road"], LANDINGS["mine_road"][1]

    def test_hidden_hud_during_skip_cannot_restart_bridge_or_tunnel(self):
        road, landing = self.accept_mine_transfer()
        self.assertIsNone(self.drive.snapshot(self.api.pos).get("target"))
        self.drive.tick(self.api, None, False, True)
        self.api.pos = road[RIDE_STOPS["mine_road"] - 2]
        self.now += 3
        self.tick(self.offer)
        self.assertIsNone(self.api.target)
        self.api.pos = road[landing]
        self.tick()
        self.now += 3
        self.tick()
        self.assertEqual(self.api.target, road[landing + 1])
        self.api.session.send_json.assert_called_once()

    def test_old_bridge_positions_and_checkpoints_are_ignored_after_landing(self):
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                road, landing = self.accept_mine_transfer()
                self.api.pos = road[landing]
                self.tick()
                self.now += 3
                self.tick()
                self.assertEqual(self.api.target, road[landing + 1])
                if hidden:
                    self.drive.tick(self.api, None, False, False)
                for pos in (road[RIDE_STOPS["mine_road"] - 1], POINTS["arzamas"][21], road[landing-2]):
                    self.api.pos = pos
                    self.drive.tick(self.api, self.stage, True, True, offer=self.offer,
                                    checkpoint=(pos[0] + 4, *pos[1:]))
                    self.assertIsNone(self.api.target)
                self.assertEqual(len(self.api.moves), 1)
                self.api.pos = road[landing + 7]
                self.tick()
                self.assertEqual(self.api.target, road[landing + 8])
                self.api.session.send_json.assert_called_once()

    def test_already_passed_landing_samples_are_never_retried(self):
        for mode in ("active", "cleared", "paused", "ahead_on_arrival"):
            with self.subTest(mode=mode):
                road, landing = self.accept_mine_transfer()
                self.api.pos = road[landing]
                if mode == "ahead_on_arrival":
                    self.api.pos = (2433.98, 1703.1, 13.10)
                self.tick()
                self.now += 3
                self.tick()
                if mode == "ahead_on_arrival":
                    self.assertEqual(self.api.target, road[landing + 2])
                    continue
                if mode == "paused":
                    self.tick(ready=False)
                elif mode == "cleared":
                    self.api.target = None
                self.api.pos = road[landing + 2]
                self.tick()
                self.assertEqual(self.api.target, road[landing + 3])
                self.assertFalse(self.drive.failed)

    def test_late_arrival_gets_full_stop_before_departure(self):
        road, landing = self.accept_mine_transfer()
        self.now += 14
        self.api.pos = road[landing]
        self.tick()
        self.now += 1
        self.tick()
        self.assertFalse(self.drive.failed)
        self.assertIsNone(self.api.target)
        self.now += 2
        self.tick()
        self.assertEqual(self.api.target, road[landing + 1])
        self.api.session.send_json.assert_called_once()

    def test_correction_after_timeout_cannot_extend_the_wait(self):
        road, landing = self.accept_mine_transfer()
        self.now += 14
        self.api.pos = road[landing]
        self.tick()
        self.now += 2
        self.api.pos = road[RIDE_STOPS["mine_road"]]
        self.tick()
        self.tick()
        self.assertTrue(self.drive.failed)
        self.assertFalse(self.api.moves)
        self.api.session.send_json.assert_called_once()

    def test_local_position_change_cancels_stale_command_before_next_sync(self):
        road, landing = self.accept_mine_transfer()
        self.api.pos = road[landing]
        self.tick()
        self.now += 3
        self.tick()
        self.drive.on_position(self.api, self.api.pos)
        self.assertEqual(self.api.target, road[landing + 1])
        for offset in (2, 8, 1):
            self.api.pos = road[landing + offset]
            self.drive.on_position(self.api, self.api.pos)
            self.assertIsNone(self.api.target)
            self.tick()
            self.assertFalse(self.drive.failed)
            self.assertEqual(self.api.target, road[landing + offset + 1])
        self.api.session.send_json.assert_called_once()

    def test_landing_restarts_after_correction_and_loss_of_driver(self):
        self.begin("mine_road")
        self.tick(self.offer)
        self.now += 1
        self.tick(self.offer)
        self.api.pos = (2433.94, 1704.53, 13.92)
        self.tick()
        self.now += 2
        self.api.pos = (2433.94, 1704.54, 13.08)
        self.tick()
        self.now += 2
        self.tick(driver=False)
        self.tick()
        self.now += 2
        self.api.session.players.bot.get_velocity.return_value = (0, 0, 0.04)
        self.tick()
        self.api.session.players.bot.get_velocity.return_value = (0, 0, 0)
        self.tick()
        self.now += 2
        self.tick(self.offer)
        self.assertFalse(self.api.moves)
        self.now += 1
        self.tick()
        self.assertEqual(self.api.target, (2433.96, 1703.75, 13.1))
        self.api.session.send_json.assert_called_once()

    def test_velocity_position_and_pause_restart_the_stop_timer(self):
        for key in LANDINGS:
            self.begin(key)
            velocity = self.api.session.players.bot.get_velocity
            velocity.return_value = (0, 0.01, 0)
            self.tick(self.offer)
            self.now = 3
            self.tick(self.offer)
            velocity.return_value = (0, 0, 0)
            self.tick(self.offer)
            self.now = 3.9
            x, y, z = self.api.pos
            self.api.pos = x + 0.04, y, z
            self.tick(self.offer)
            self.now = 4.1
            self.tick(self.offer)
            self.tick(self.offer, ready=False)
            self.now = 5
            self.tick(self.offer)
            self.api.session.send_json.assert_not_called()
            self.now = 6
            self.tick(self.offer)
            self.api.session.send_json.assert_called_once()

    def test_no_offer_wait_at_home_and_keep_full_road_to_mine(self):
        for key in LANDINGS:
            self.begin(key)
            self.tick()
            self.now += 1.99
            self.tick()
            self.assertFalse(self.api.moves)
            self.now += 0.1
            self.tick()
            if key == "mine_road":
                self.assertEqual(self.api.target, POINTS[key][RIDE_STOPS[key]+1])
            else:
                self.assertFalse(self.api.moves)
                self.assertIn("предложение", self.drive.status)
                self.api.pos = POINTS["home_park"][0]
                self.tick()
                self.assertEqual(self.api.target, POINTS["home_park"][1])
            self.api.session.send_json.assert_not_called()

    def test_ordinary_notification_close_expiry_and_task_change(self):
        menus = StoryMenus()
        for stage in ("drive_shop", "drive_arzamas", "enter_mine", "gift"):
            menus.enter(stage)
            menus.receive(13, OFFER, Interfaces)
            self.assertIsNone(menus.ride_offer)
        for stage in ("drive_mine", "return_final"):
            menus.enter(stage)
            menus.receive(13, OFFER, Interfaces)
            self.assertIsNotNone(menus.ride_offer)
            active = menus.ride_offer
            menus.receive(13, {"o": 1, "t": 1, "s": -1, "b": 1, "i": "Прогресс сохранён"}, Interfaces)
            self.assertIs(menus.ride_offer, active)
            menus.receive(13, {"c": 1}, Interfaces)
            self.assertIsNone(menus.ride_offer)
            menus.receive(13, OFFER, Interfaces)
            menus.enter("enter_mine")
            self.assertIsNone(menus.ride_offer)

    def test_no_response_on_stale_far_or_replaced_motion(self):
        for case in ("far", "elsewhere", "unrelated", "disconnected", "changed", "expired", "closed", "moving"):
            with self.subTest(case=case):
                self.begin()
                self.tick(self.offer)
                self.now = 2
                if case == "far":
                    self.api.pos = POINTS["home_road"][0]
                elif case == "elsewhere":
                    end = POINTS["home_road"][-1]
                    self.api.pos = (end[0]+30, *end[1:])
                elif case == "unrelated":
                    self.api.target = (0, 0, 0)
                elif case == "disconnected":
                    self.api.connected = False
                elif case == "expired":
                    self.now = 11
                elif case == "moving":
                    self.api.session.players.bot.get_velocity.side_effect = [(0, 0, 0), (0.01, 0, 0)]
                self.tick(None if case == "closed" else self.offer, current=lambda: case != "changed")
                self.api.session.send_json.assert_not_called()
                self.assertFalse(self.api.stops)

    def test_rejoin_past_the_bridge_stop_cannot_use_an_old_banner(self):
        self.begin("mine_road")
        x, y, z = self.api.pos
        self.api.pos = (x, y + 5, z)
        self.tick(self.offer)
        self.assertEqual(self.api.target, POINTS["mine_road"][RIDE_STOPS["mine_road"]+1])
        self.api.session.send_json.assert_not_called()

    def test_rejection_and_timeout_do_not_repeat_or_advance(self):
        for key in LANDINGS:
            for reject in (False, True):
                self.begin(key)
                self.api.session.send_json.return_value = not reject
                self.tick(self.offer)
                self.now += 1
                self.tick(self.offer)
                self.assertEqual(self.drive.failed, reject)
                self.now += 15
                self.tick(self.offer)
                self.tick(self.offer)
                self.assertTrue(self.drive.failed)
                self.assertIn("отклонён" if reject else "15 с", self.drive.status)
                self.assertIsNone(self.api.target)
                self.api.session.send_json.assert_called_once()


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.api = Car((2307, -1910, 21))
        self.api.sync = "onfoot"
        self.api.seat = {"vehicle_id": 0}
        self.api.vehicles = {17: dict(vehicle_id=17, model_id=1, x=2307, y=-1918, z=21, rotation=0)}
        self.transport = StoryTransport()
        self.transport.car = self.transport.parked = (17, 1)
        self.transport.parked_at = (2307, -1918, 21)
        self.actions = StoryActions()
        self.actions.enter("enter_style_car")

    def enter(self, icons=None, **options):
        self.transport.enter(self.actions, self.api, self.actions.stage, None, icons or {}, **options)

    def test_live_approach_once_and_no_reboard_during_delayed_sync(self):
        self.enter()
        self.enter()
        self.assertEqual(self.api.moves, [((2304.908, -1915.342, 21), 0.15)])
        self.api.arrive()
        self.enter()
        self.assertEqual(self.api.target, (2305.087, -1917.414, 21))
        self.api.arrive()
        with patch("time.monotonic", return_value=0) as now:
            self.enter()
            now.return_value = 0.49
            self.enter()
            self.api.setbotvehicle.assert_not_called()
            now.return_value = 0.5
            self.enter()
        self.actions.enter("drive_style")
        self.enter()
        self.api.setbotvehicle.assert_called_once_with(17, seat_id=0, switch_state_after=3.16)

    def test_recorded_shop_walk_waits_at_door_for_both_task_and_final_line(self):
        self.actions.enter("exit_shop")
        self.api.pos = (2307.3645, -1912.1227, 21.8525)
        self.api.vehicles[17].update(x=2307.6055, y=-1917.1482, z=21.8525, rotation=4.252855)
        for expected in [(2305.3218, -1914.6523), (2305.6541, -1916.7057)]:
            self.enter(call_pending=True)
            for actual, recorded in zip(self.api.target, expected):
                self.assertAlmostEqual(actual, recorded, places=3)
            self.api.arrive()
        with patch("time.monotonic", return_value=310.764) as now:
            self.enter(call_pending=True)
            now.return_value = 322
            self.enter()
            self.actions.enter("enter_style_car")
            self.enter(call_pending=True)
            now.return_value = 328.584
            self.enter()
            self.api.setbotvehicle.assert_not_called()
            now.return_value += 0.5
            self.enter()
            self.enter()
        self.assertEqual(len(self.api.moves), 2)
        self.api.setbotvehicle.assert_called_once_with(17, seat_id=0, switch_state_after=3.16)

    def test_shop_return_uses_live_heading_and_rechecks_parking_before_boarding(self):
        self.api.vehicles[17]["rotation"] = 90
        self.api.pos = (2302, -1918, 21.85)
        self.enter()
        self.assertEqual(self.api.target, (2304.342, -1920.092, 21.85))
        self.api.arrive()
        self.enter()
        self.assertEqual(self.api.target, (2306.414, -1919.913, 21.85))
        self.api.arrive()
        with patch("time.monotonic", return_value=0) as now:
            self.enter()
            now.return_value = 1
            self.api.vehicles[17]["x"] += 4
            self.enter()
            self.api.vehicles[17]["x"] -= 4
            self.enter(current=lambda: False)
            self.api.setbotvehicle.assert_not_called()
            self.assertIsNone(self.api.target)
            self.enter()
        self.api.setbotvehicle.assert_called_once_with(17, seat_id=0, switch_state_after=3.16)

    def test_post_shop_car_can_stream_in_late_with_a_new_id(self):
        self.actions.enter("exit_shop")
        car = self.api.vehicles.pop(17)
        self.enter(call_pending=True)
        self.assertIsNone(self.api.target)
        self.api.vehicles[23] = dict(car, vehicle_id=23)
        self.enter(call_pending=True)
        self.api.arrive()
        self.enter(call_pending=True)
        self.api.arrive()
        self.enter()
        self.api.setbotvehicle.assert_not_called()
        self.actions.enter("enter_style_car")
        with patch("time.monotonic", return_value=10) as now:
            self.enter()
            now.return_value = 10.5
            self.enter()
        self.api.setbotvehicle.assert_called_once_with(23, seat_id=0, switch_state_after=3.16)
        self.assertEqual(self.transport.car, (23, 1))

    def test_second_shop_boards_once_at_the_assigned_car_only(self):
        self.actions.enter("enter_second_car")
        self.api.pos = (2199.864, -1788.021, 21.797)
        self.transport.parked_at = POINTS["arzamas"][0]
        car = self.api.vehicles[17]
        car.update(x=2204, y=-1786.375, z=20.982)
        self.enter()
        car.update(x=2199.491, model_id=99)
        self.enter()
        car.update(model_id=1)
        self.enter(current=lambda: False)
        self.api.setbotvehicle.assert_not_called()
        self.assertIsNone(self.api.target)
        self.enter()
        self.enter()
        self.api.setbotvehicle.assert_called_once_with(17, seat_id=0, switch_state_after=2.29)

    def test_freeze_interrupts_only_our_approach_then_resumes(self):
        self.enter()
        self.transport.stop_return(self.api)
        self.enter()
        self.assertEqual(self.api.stops, [1])
        self.assertEqual(self.api.target, (2304.908, -1915.342, 21))
        self.api.arrive()
        self.enter()
        self.api.arrive()
        with patch("time.monotonic", return_value=0) as now:
            self.enter()
            now.return_value = 1
            self.enter()
        self.api.setbotvehicle.assert_called_once_with(17, seat_id=0, switch_state_after=3.16)

    def test_many_cars_require_unique_pin_for_known_id(self):
        self.api.vehicles[18] = dict(vehicle_id=18, model_id=1, x=2307, y=-1917, z=21)
        self.enter()
        self.assertIsNone(self.api.target)
        pin = dict(type=85, style=0, position=(2307, -1917, 21))
        self.enter({3: pin, 4: dict(pin, position=(2311, -1917, 21))})
        self.assertIsNone(self.api.target)
        self.enter({3: pin})
        self.assertEqual(self.api.target, (2304.908, -1915.342, 21))

    def test_missing_or_distant_car_wrong_level_and_reused_id(self):
        original = self.api.vehicles[17]
        for changes in (dict(x=2360), dict(x=float("nan")), dict(model_id=3), dict(z=26),
                        dict(interior=1), dict(vehicle_id=18), dict(rotation=float("nan")), dict(rotation=None),
                        dict(x=2311)):
            self.api.vehicles = {17: {**original, **changes}}
            self.enter()
        self.api.vehicles = {}
        self.enter()
        self.assertIsNone(self.api.target)
        self.api.setbotvehicle.assert_not_called()

    def test_leave_only_after_stopping_at_mine_or_home_parking(self):
        for stage, key in (("enter_mine", "mine_road"), ("return_final", "home_park")):
            with self.subTest(stage=stage):
                self.actions.enter(stage)
                api = Car(POINTS[key][0])
                with patch("time.monotonic", return_value=0) as now:
                    self.transport.exit(self.actions, api)
                    now.return_value = 10
                    api.pos = POINTS[key][-1]
                    self.transport.exit(self.actions, api)
                    if key == "mine_road":
                        now.return_value = 13
                        api.session.players.bot.get_velocity.return_value = (0.01, 0, 0)
                        self.transport.exit(self.actions, api)
                        api.session.players.bot.get_velocity.return_value = (0, 0, 0)
                        self.transport.exit(self.actions, api)
                    deadline = 16 if key == "mine_road" else 11
                    now.return_value = deadline - 0.01
                    self.transport.exit(self.actions, api)
                    api.setbotvehicle.assert_not_called()
                    now.return_value = deadline
                    self.transport.exit(self.actions, api)
                    self.transport.exit(self.actions, api)
                    api.setbotvehicle.assert_called_once_with(0)

    def test_free_rental_menu_variants_reject_ambiguous_or_paid_rows(self):
        menu = dict(dialog_id=25, dialog_style=2, dialog_title="Вызов транспорта",
                    dialog_button1="Выбрать", dialog_info="Ласточка дяди Славы\tБесплатно")
        for style, body, index in (
                (2, menu["dialog_info"], 0),
                (4, "1. Ласточка дяди Славы\tБесплатно\tВызвать", 0),
                (5, "Номер\tНазвание\tСтоимость\n1\tТакси\t300\n2\tЛасточка дяди Славы\tБесплатно", 1)):
            data = dict(menu, dialog_style=style, dialog_info=body)
            self.assertEqual(dialog_choice("parking", data), {"r": 1, "l": index})
            self.assertIsNone(dialog_choice("enter_first", data))
            for bad in (body + "\n" + menu["dialog_info"], body.replace("Бесплатно", "300 руб"),
                        body.replace("Бесплатно", "Бесплатно\t100 BC")):
                self.assertIsNone(dialog_choice("parking", dict(data, dialog_info=bad)))

    def test_engine_captions_only_after_first_boarding(self):
        for prompt in OPTIONAL_TASKS["start_engine"][1]:
            guard = StoryGuard()
            for row in MILESTONES[:4]:
                guard.observe(row["task"])
            guard.observe("Сесть в “ласточку” дяди Славы")
            guard.observe(prompt)
            self.assertEqual(guard.snapshot()["stage_id"], "start_engine")
            guard.observe(MILESTONES[5]["task"])
            self.assertEqual(guard.snapshot()["stage_id"], "drive_shop")

    def test_vehicle_guide_survives_task_change_and_retries_only_if_frozen(self):
        menus = StoryMenus()
        menus.enter("parking")
        api = Mock()
        with patch("time.monotonic", return_value=0) as now:
            menus.receive(87, {"o": 1, "id": 21}, Interfaces)
            menus.enter("enter_first")
            self.assertTrue(menus.shop_guide_pending)
            self.assertIsNone(menus.next_prompt(0))
            for t in (2.7, 5.5, 8.3):
                now.return_value = t
                prompt = menus.next_prompt(0, frozen=True)
                menus.start_prompt(prompt)
                prompt.send(api)
                menus.sent_prompt(prompt)
                self.assertIsNone(menus.next_prompt(0, frozen=True))
            now.return_value = 12
            self.assertIsNone(menus.next_prompt(0, frozen=True))
            self.assertFalse(menus.shop_guide_pending)
            api.session.send_json.assert_called_with(87, {"c": 1}, packet_name="interface_vehicle_hint_close")
            self.assertEqual(api.session.send_json.call_count, 3)

    def test_vehicle_guide_close_before_timer_cancels_the_click(self):
        menus = StoryMenus()
        menus.enter("enter_first")
        with patch("time.monotonic", return_value=0) as now:
            menus.receive(87, {"o": 1, "id": 21}, Interfaces)
            menus.receive(87, {"c": 1, "id": 21}, Interfaces)
            now.return_value = 5
            self.assertIsNone(menus.next_prompt(0))
            self.assertFalse(menus.shop_guide_pending)
