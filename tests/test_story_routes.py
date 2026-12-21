"""Recorded paths must stay local and must not advance the quest by themselves."""
import json
import math
from pathlib import Path
import unittest
from unittest.mock import Mock

from story_actions import StoryActions
from story_gps import DRIVE_TASKS, LiveGPSDriver
from story_log import format_story_log
from story_guard import MILESTONES
from story_interfaces import SHOP_CALL_POINT
from story_routes import INDOOR_LEGS, RecordedRoute, routes
from story_shop import FIRST_DOOR, MEDKIT_COUNTER, SHOP_EXIT
from story_styling import GARAGE

CAR = (17, 1)


class Client:
    def __init__(self, key):
        self.pos = routes()[key]["points"][0]
        self.interior = int(key in INDOOR_LEGS)
        self.sync = "vehicle" if key.endswith(".vehicle") else "onfoot"
        self.target = None
        self.moves = []
        self.stops = []

    def getbotsyncstate(self):
        return self.sync

    def getbotinterior(self):
        return self.interior

    def getbotposition(self):
        return self.pos

    def getbotvehicle(self):
        return {"seat_id": 0, "vehicle_id": CAR[0]}

    def getbottargetposition(self):
        return self.target

    def MoveToCoord(self, *xyz, mode, stop_on_dialog, randomization, **kwargs):
        assert self.target is None and stop_on_dialog and randomization == 0
        self.moves.append((mode, xyz))
        self.target = xyz
        return len(self.moves)

    def StopMoveToCoord(self, movement_id):
        self.stops.append(movement_id)
        if movement_id == len(self.moves):
            self.target = None

    def arrive(self):
        self.pos, self.target = self.target, None


class TestRecordedRoute(unittest.TestCase):
    def test_recorded_points_are_ordered_and_continuous(self):
        self.assertEqual(len(routes()), 27)
        for key, leg in routes().items():
            samples = leg["pcap_seconds"]
            points = leg["points"]
            self.assertEqual(len(samples), len(points), key)
            self.assertGreaterEqual(len(points), 2)
            self.assertEqual(samples, sorted(set(samples)), key)
            self.assertTrue(all(0 < xyz[2] < 1100 for xyz in points))
            for a, b in zip(points, points[1:]):
                driving = key.endswith(".vehicle")
                self.assertLessEqual(math.dist(a, b), 10 if driving else 4, key)
                self.assertLessEqual(abs(a[2] - b[2]), 2.2 if driving else 1.6, key)
        self.assertEqual(routes()["drive_shop.walk"]["points"][-1], list(FIRST_DOOR))
        self.assertEqual(routes()["return_final.walk"]["points"][-1], [2749.35, -2441.55, 21.81])

    def test_raksamp_waypoints_survive_subdivision_and_movement_in_order(self):
        raw = json.loads((Path(__file__).resolve().parents[1] / "story_routes.json").read_text(encoding="utf-8"))
        for key, count in (("drive_shop.vehicle", 26), ("drive_shop.walk", 3), ("drive_style.vehicle", 32)):
            with self.subTest(key=key):
                anchors = raw[key]["points"]
                self.assertEqual(len(anchors), count)
                stage, mode = key.split(".")
                api, runner = Client(key), RecordedRoute()
                for _ in routes()[key]["points"]:
                    runner.tick(api, stage, True, CAR, door_target=FIRST_DOOR if mode == "walk" else None)
                    if runner.finish:
                        break
                    api.arrive()
                self.assertEqual(runner.finish, raw[key]["finish"])
                visited = [anchors[0]] + [list(xyz) for _, xyz in api.moves]
                self.assertEqual(visited, routes()[key]["points"])
                cursor = 0
                for a, b in zip(anchors, anchors[1:]):
                    end = visited.index(b, cursor + 1)
                    for p in visited[cursor + 1:end]:
                        self.assertAlmostEqual(math.dist(a, p) + math.dist(p, b), math.dist(a, b))
                    cursor = end
                self.assertEqual(cursor, len(visited) - 1)
        self.assertEqual(raw["drive_shop.vehicle"]["points"][21], list(SHOP_CALL_POINT))
        self.assertEqual(raw["drive_shop.walk"]["points"], [
            [2305.692871, -1917.777710, 21.852501], [2307.830811, -1913.868652, 21.852501], list(FIRST_DOOR)])
        self.assertEqual(raw["drive_style.vehicle"]["points"][0], [2307.605, -1917.152, 21.036])
        self.assertEqual(raw["drive_style.vehicle"]["points"][-1], [2313.583, -2607.240, 21.007])
        self.assertEqual(routes()["medkit_buy.walk"]["points"][-1], list(MEDKIT_COUNTER))
        self.assertEqual(routes()["exit_shop.walk"]["points"], [list(MEDKIT_COUNTER), list(SHOP_EXIT)])

    def test_all_legs_in_order(self):
        self.assertEqual({key.split(".")[0] for key in routes() if key.endswith(".vehicle")}, DRIVE_TASKS)
        runner = RecordedRoute()
        for key, leg in routes().items():
            with self.subTest(key=key):
                api = Client(key)
                name, mode = key.split(".")
                stage = "uniform" if name == "dig" else name
                self.assertIn(stage, {m["id"] for m in MILESTONES})
                for _ in range(len(leg["points"]) + 1):
                    busy = runner.tick(api, stage, True, CAR, hired=name == "dig")
                    if runner.finish:
                        break
                    self.assertTrue(busy)
                    self.assertIsNotNone(api.target, runner.status)
                    self.assertEqual(api.moves[-1][0], mode)
                    self.assertLessEqual(math.dist(api.pos, api.target), 20 if mode == "vehicle" else 5)
                    api.arrive()
                self.assertEqual(runner.finish, leg["finish"])
                self.assertEqual(busy, runner.finish != "handoff")
                self.assertLessEqual(math.dist(api.pos, leg["points"][-1]), .18)

    def test_pause_resume_and_stage_change(self):
        api = Client("drive_shop.vehicle")
        runner = RecordedRoute()
        runner.tick(api, "drive_shop", True, CAR)
        target = api.target
        runner.tick(api, "drive_shop", False, CAR)
        self.assertEqual(api.stops, [1])
        runner.tick(api, "drive_shop", True, CAR)
        self.assertEqual(api.target, target)
        runner.tick(api, None, False, CAR)
        self.assertEqual(api.stops, [1, 2])

    def test_garage_marker_applies_between_commands_and_stays_fixed_in_motion(self):
        api = Client("drive_style.vehicle")
        points = routes()["drive_style.vehicle"]["points"]
        runner = RecordedRoute()
        api.pos = points[-3]
        runner.tick(api, "drive_style", True, CAR)
        self.assertEqual(api.target, tuple(points[-2]))
        api.arrive()
        runner.tick(api, "drive_style", True, CAR, parking_target=GARAGE)
        self.assertEqual(api.target, GARAGE)
        moved = (GARAGE[0] + 2, *GARAGE[1:])
        runner.tick(api, "drive_style", True, CAR, parking_target=moved)
        self.assertEqual(runner.goal, GARAGE)
        self.assertEqual(api.target, GARAGE)
        api.arrive()
        runner.tick(api, "drive_style", True, CAR)
        self.assertEqual(runner.finish, "wait")
        self.assertEqual(api.pos, GARAGE)
        self.assertIsNone(api.target)

    def test_transfer_cancels_active_door_movement_in_either_event_order(self):
        for key, new_interior, position in (
                ("drive_shop.walk", 1, (1545.65, 416.5, 1001.04)),
                ("enter_shop.walk", 1, (1545.62, 416.5, 1001.04)),
                ("exit_shop.walk", 0, (2307.36, -1912.12, 21.85)),
                ("exit_second_shop.walk", 0, (2241.75, -1793.65, 21.76)),
                ("enter_mine.walk", 3, (522.62, 517.62, 1000.31)),
                ("exit_mine.walk", 0, (2379.09, 1668.93, 13.77))):
            events = [{"position": position}, {"interior": new_interior}]
            for first, second in (events, events[::-1]):
                with self.subTest(key=key, first=first):
                    api = Client(key)
                    runner = RecordedRoute()
                    runner.tick(api, key.split(".")[0], True, CAR)
                    self.assertIsNotNone(api.target)
                    runner.on_transfer(api, position=api.pos)
                    runner.on_transfer(api, interior=0 if new_interior else 1)
                    self.assertEqual(api.stops, [])
                    runner.on_transfer(api, **first)
                    self.assertIsNone(api.target)
                    self.assertIsNone(runner.move_id)
                    self.assertTrue(runner.tick(api, key.split(".")[0], True, CAR))
                    self.assertIsNone(api.target, "Old route resumed during the transfer")
                    runner.on_transfer(api, **second)
                    self.assertEqual(api.stops, [1])

    def test_transfer_does_not_cancel_a_new_movement_or_the_car(self):
        api = Client("drive_shop.walk")
        runner = RecordedRoute()
        runner.tick(api, "drive_shop", True, CAR)
        api.arrive()
        api.MoveToCoord(9, 8, 7, mode="walk", stop_on_dialog=True, randomization=0)
        runner.on_transfer(api, interior=1)
        self.assertEqual(api.target, (9, 8, 7))
        api = Client("drive_shop.vehicle")
        runner.tick(api, "drive_shop", True, CAR)
        runner.on_transfer(api, interior=1)
        self.assertEqual(api.stops, [])

    def test_marker_report_uses_only_a_completed_current_leg(self):
        api = Client("enter_mine.walk")
        api.session = Mock()
        api.session.connected = api.session.sync.enabled = True
        api.session.players.bot.frozen = False
        api.getbotinterior = Mock(return_value=0)
        runner = RecordedRoute()
        runner.tick(api, "enter_mine", True, CAR)
        self.assertFalse(runner.sync_marker(api))
        for _ in routes()["enter_mine.walk"]["points"]:
            api.arrive()
            runner.tick(api, "enter_mine", True, CAR)
            if runner.finish:
                break
        self.assertTrue(runner.sync_marker(api))
        runner.on_transfer(api, interior=1)
        self.assertFalse(runner.sync_marker(api))
        api.session.sync.send_player_sync.assert_called_once_with()

    def test_no_travel_from_other_spawn_or_wrong_seat(self):
        api = Client("drive_shop.vehicle")
        runner = RecordedRoute()
        runner.tick(api, "drive_shop", True, (99, 1))
        api.pos = (1, 2, 3)
        self.assertFalse(runner.tick(api, "drive_shop", True, CAR))
        api.pos = routes()["medkit_buy.walk"]["points"][0]
        api.sync = "onfoot"
        self.assertFalse(runner.tick(api, "drive_shop", True, CAR))
        self.assertFalse(api.moves)

    def test_stalled_leg_stops_once(self):
        api = Client("return_first.walk")
        clock = [0]
        runner = RecordedRoute(lambda: clock[0])
        runner.tick(api, "return_first", True, CAR)
        clock[0] += 7
        runner.tick(api, "return_first", True, CAR)
        self.assertTrue(runner.failed)
        self.assertTrue(runner.tick(api, "return_first", True, CAR))
        self.assertEqual(api.stops, [1])
        self.assertEqual(len(api.moves), 1)

    def test_exit_hud_lags_behind_the_walk_to_the_car(self):
        for stage, walk, boarding in (("exit_shop", "drive_style.walk", "enter_style_car"),
                                      ("exit_shop", "drive_style.walk", "drive_style"),
                                      ("exit_second_shop", "enter_second_car.walk", "enter_second_car"),
                                      ("exit_mine", "enter_return_car.walk", "enter_return_car")):
            for interior_first in (True, False):
                with self.subTest(stage=stage, boarding=boarding, interior_first=interior_first):
                    api = Client(stage + ".walk")
                    runner = RecordedRoute()
                    runner.tick(api, stage, True, CAR)
                    self.assertIsNotNone(api.target)
                    outside = routes()[walk]["points"][0]
                    for event in (interior_first, not interior_first):
                        if event:
                            api.interior = 0
                            runner.on_transfer(api, interior=0)
                        else:
                            api.pos = outside
                            runner.on_transfer(api, position=outside)
                        self.assertTrue(runner.tick(api, stage, True, CAR))
                        if api.interior or api.pos != outside:
                            self.assertIsNone(api.target, "must wait for both position and world")
                    self.assertEqual(runner.key, walk)
                    self.assertIsNotNone(api.target)
                    for _ in routes()[walk]["points"]:
                        api.arrive()
                        self.assertTrue(runner.tick(api, stage, True, CAR))
                        if runner.finish:
                            break
                    self.assertIsNone(api.target)
                    self.assertIn("машины", runner.status)
                    self.assertTrue(runner.tick(api, stage, True, CAR))
                    self.assertFalse(runner.tick(api, boarding, True, CAR))
                    self.assertIsNone(api.target, "must not walk back when caption catches up")

    def test_station_call_holds_at_car_until_the_canister_task(self):
        api = Client("leave_fuel.vehicle")
        runner = RecordedRoute()
        for _ in routes()["leave_fuel.vehicle"]["points"]:
            runner.tick(api, "leave_fuel", True, CAR)
            if runner.finish:
                break
            api.arrive()
        self.assertEqual(runner.finish, "exit")
        api.sync = "onfoot"
        for _ in range(5):
            self.assertTrue(runner.tick(api, "leave_fuel", True, CAR))
            self.assertIsNone(api.target)
            self.assertIn("канистру", runner.status)
        for _ in range(len(routes()["canister.walk"]["points"]) + 1):
            self.assertTrue(runner.tick(api, "canister", True, CAR))
            if runner.finish:
                break
            api.arrive()
        self.assertEqual(runner.key, "canister.walk")
        self.assertEqual(runner.finish, "interact")
        self.assertIsNone(api.target)

    def test_early_hud_change_on_ramp_does_not_reverse_or_cut_the_turn(self):
        first = routes()["drive_arzamas.vehicle"]
        second = routes()["drive_mine.vehicle"]
        self.assertEqual(first["points"][-1], second["points"][0])
        self.assertEqual(first["pcap_seconds"][-1], second["pcap_seconds"][0])
        api = Client("drive_arzamas.vehicle")
        runner = RecordedRoute()
        until = next(i for i, t in enumerate(first["pcap_seconds"]) if t > 556)
        for _ in first["points"]:
            runner.tick(api, "drive_arzamas", True, CAR)
            if runner.index >= until:
                break
            api.arrive()
        original = api.target
        runner.tick(api, "drive_mine", True, CAR)
        self.assertEqual(api.target, original)
        self.assertFalse(api.stops)
        for _ in first["points"]:
            if api.target:
                api.arrive()
            runner.tick(api, "drive_mine", True, CAR)
            if runner.key == "drive_mine.vehicle":
                break
        self.assertEqual(api.pos, tuple(second["points"][0]))
        self.assertEqual(api.target, tuple(second["points"][1]))
        self.assertFalse(api.stops)

    def test_join_facing_forward_and_keep_recorded_path_despite_far_gps(self):
        api = Client("leave_fuel.vehicle")
        a, b = routes()["leave_fuel.vehicle"]["points"][:2]
        api.pos = tuple(.7*x + .3*y for x,y in zip(a, b))
        gps = LiveGPSDriver()
        gps.enter(api, "leave_fuel")
        gps.goal = (2300, -1900, 21)
        runner = RecordedRoute()
        self.assertTrue(runner.tick(api, "leave_fuel", True, CAR, gps=gps))
        self.assertEqual(api.target, tuple(b))
        self.assertFalse(gps.owned)

    def test_fallback_gps_completes_one_step_before_joining_recorded_road(self):
        stage = "leave_fuel"
        api = Client("leave_fuel.vehicle")
        x, y, z = api.pos
        api.pos = (x+21, y, z)
        gps = LiveGPSDriver()
        runner = RecordedRoute()
        self.assertFalse(runner.tick(api, stage, True, CAR, gps=gps))
        live = dict(stage=stage, race=((x, y, z), (x-2, y, z)))
        gps.tick(api, stage, api.pos, True, live)
        self.assertTrue(gps.owned)
        api.pos = (x+4, y, z)
        self.assertFalse(runner.tick(api, stage, True, CAR, gps=gps))
        self.assertEqual(len(api.moves), 1)
        api.arrive()
        self.assertTrue(runner.tick(api, stage, True, CAR, gps=gps))
        self.assertFalse(gps.owned)
        self.assertEqual(api.target, tuple(routes()["leave_fuel.vehicle"]["points"][1]))
        self.assertFalse(api.stops)

    def test_recover_once_without_skipping_a_point(self):
        api = Client("parking.walk")
        runner = RecordedRoute()
        runner.tick(api, "parking", True, CAR)
        api.target = None
        runner.tick(api, "parking", True, CAR)
        self.assertEqual(api.moves, [api.moves[0], api.moves[0]])
        api.target = None
        runner.tick(api, "parking", True, CAR)
        self.assertTrue(runner.failed)
        self.assertEqual(len(api.moves), 2)

    def test_correct_world_and_height_are_required(self):
        api = Client("uniform.walk")
        runner = RecordedRoute()
        api.interior = 0
        self.assertTrue(runner.tick(api, "uniform", True, CAR))
        self.assertFalse(api.moves)
        api.interior = 1
        api.pos = (*api.pos[:2], api.pos[2]+8)
        self.assertFalse(runner.tick(api, "uniform", True, CAR))
        self.assertFalse(api.moves)

    def test_dig_site_waits_for_mining_or_delivery_instead_of_another_label(self):
        api = Client("dig.walk")
        api.pos = routes()["dig.walk"]["points"][-1]
        runner = RecordedRoute()
        self.assertFalse(runner.tick(api, "uniform", True, CAR, hired=True))
        actions = StoryActions()
        actions.enter("uniform")
        actions.sent.add("dialog")
        label = dict(text="Место добычи руды", position=(541, 525, 999))
        actions.tick_mine(api, "uniform", [label], api.pos, True, at_dig_site=True)
        self.assertFalse(api.moves)
        self.assertIn("на месте добычи", actions.status)

    def test_log_distance_includes_turns_and_retains_next_point_on_pause(self):
        api = Client("enter_mine.walk")
        runner = RecordedRoute()
        runner.tick(api, "enter_mine", True, CAR)
        runner.tick(api, "enter_mine", False, CAR)
        status = runner.snapshot(api.pos)
        expected = sum(math.dist(a, b) for a, b in zip(routes()[runner.key]["points"],
                                                         routes()[runner.key]["points"][1:]))
        self.assertEqual(status["remaining"], round(expected, 1))
        self.assertGreater(status["remaining"], math.dist(api.pos, status["goal"]))
        details = {"character": {"position": api.pos}, "story_route": status}
        log = format_story_log(1, {"online": True}, details, True)
        self.assertIn("Конец участка · 2378.58", log)
        self.assertIn("Цель движения · 2380.60", log)
        self.assertIn(f"осталось {expected:.1f} м", log)
