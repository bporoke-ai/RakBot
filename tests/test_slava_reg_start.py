"""Offline SLAVA REG starts. No Telegram, network traffic or real accounts."""
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rakbot
from slava_routes import APPROACH_TASK, ARRIVAL, ALTERNATE_SPAWN, REG_ROUTES, ROUTES, locate_reg
from stations import STATIONS, station_at
from tutorial import KIOSK_TASK, npc_answer, slava_interaction_ready

ENGINE = Path(os.environ.get("RAKBOT_TEST_ENGINE", rakbot.ENGINE))
# Standing coordinates and heading just before the interaction in the six clips.
CLIPS = (
    (25, (-2161.70, 1557.38, 9.88), (-2169.75, 1549.91, 9.88), 158.48),
    (28, (1802.24, 2524.31, 14.65), (1794.22, 2528.62, 14.54), 36.86),
    (29, (-2425.60, 190.88, 26.13), (-2427.05, 188.30, 26.13), 93.91),
    (30, (2742.67, -2445.37, 21.81), (2749.16, -2442.65, 21.81), 263.38),
    (32, (-2675.29, 2006.03, 11.24), (-2684.33, 1989.00, 9.99), 78.90),
    (34, (843.84, 793.86, 13.41), (833.15, 797.21, 13.21), 63.13),
)


class MeetingTests(unittest.TestCase):
    def test_clips_and_station_landings(self):
        for number, start, end, heading in CLIPS:
            with self.subTest(clip=number):
                route, index = locate_reg(start)
                self.assertEqual((route.clip, route.goal, route.heading, index),
                                 (f"10001637{number}.mp4", end, heading, 0))
                station = STATIONS[station_at(start)]
                self.assertEqual(locate_reg(station)[0].goal, end)
                self.assertEqual(locate_reg(end)[0].goal, end)
        self.assertEqual(locate_reg(ALTERNATE_SPAWN.spawn), (ALTERNATE_SPAWN, 0))
        self.assertNotEqual(REG_ROUTES[3].goal, ROUTES[3].goal)

    def test_waterfront_rejoins_current_leg_and_rejects_unknown_locations(self):
        route = REG_ROUTES[4]
        halfway = tuple((a+b)/2 for a, b in zip(route.steps[5], route.steps[6]))
        self.assertEqual(locate_reg(halfway), (route, 6))
        for pos in (None, (0, 0, 0), (float("nan"), 0, 0), (*route.spawn[:2], 1000)):
            self.assertIsNone(locate_reg(pos))

    def test_require_named_npc_and_unambiguous_reply(self):
        goal = REG_ROUTES[0].goal
        label = dict(position=goal, text="Дядя Слава")
        for labels in ([], [label, label], [dict(label, text="Помощник")]):
            self.assertFalse(slava_interaction_ready(APPROACH_TASK, {}, labels, goal, goal))
        yes, no = dict(key=0, text="Продолжить"), dict(key=9, text="Отказаться")
        self.assertEqual(npc_answer(APPROACH_TASK, "Дядя Слава", [yes, no], slava_reg=True), 0)
        for choices in ([no], [yes, yes], [yes, dict(no, key=0)], [dict(yes, key=True), no],
                        [dict(yes, text="Пропустить"), no]):
            self.assertIsNone(npc_answer(APPROACH_TASK, "Дядя Слава", choices, slava_reg=True))
        self.assertIsNone(npc_answer(None, "Помощник", [yes, no], slava_reg=True))
        self.assertIsNone(npc_answer(KIOSK_TASK, "Дядя Слава", [yes, no], slava_reg=True))


@unittest.skipUnless((ENGINE / "bot.py").exists(), "cached PyRakBR required")
class RegisteredStart(unittest.TestCase):
    def play(self, clip, *, first="none", transfer=False, source=True, missed=0):
        from slava_worker import worker
        headless = rakbot.ensure_engine_runtime(ENGINE)
        from samp.api import BotAPI
        from samp.interfaces import build_json_packet, parse_json_payload
        from samp.packets import PacketBuilder

        number, start, goal, _ = clip
        handle = rakbot.BotProcessHandle()
        presses, replies, snapshots = [], [], []
        ticks = 0

        def ui(gui, **data):
            session.handler._handle_by_type(parse_json_payload(build_json_packet(gui, data)[1:]))

        def land(position, end):
            player.update_position(*position)
            session._emit_callback("OnSetPosition", *position)
            session.stream._handle_label_create(dict(label_id=7, x=end[0], y=end[1], z=end[2]+1,
                                                     text="{FFFF00}Дядя Слава\nПодойдите для взаимодействия"))

        def connect(api):
            nonlocal session, player
            session = api.session
            session.connected = True
            session._init_game_received.set()
            session.registration.status = lambda: {"state": "authenticated"}
            session._sender = Mock()
            session.sync.start()
            player = session.players.bot
            player.set_onfoot()
            session._emit_callback("onSpawn")
            land(start, goal)
            if first in ("early", "hidden"):
                ui(39, o=1, mq=APPROACH_TASK)
                if first == "hidden":
                    ui(39, c=1)
            elif first == "empty":
                ui(39, o=1, mq="")
            return True

        def step(_):
            nonlocal ticks
            ticks += 1
            if ticks > 250:
                handle.terminate()
                return
            snapshots.append(json.loads(profile.with_name("status.json").read_text()))
            session.sync.send_player_sync()
            for call in session._sender.send.call_args_list:
                raw = call.args[0]
                if raw == PacketBuilder.rpc_build("picked_up_interact", 18):
                    presses.append((player.get_position(), player.rotation))
                    if len(presses) <= missed:
                        continue
                    if not replies:
                        ui(63, t=1, n="Дядя Слава", d="Начнём?", b=[
                            {"bk": 1, "bn": "Отказаться"},
                            {"bk": 7, "bn": "Согласиться" if number == 25 else "Продолжить"}])
                        if first == "during":
                            ui(39, o=1, mq=APPROACH_TASK)
                    else:
                        ui(63, t=1, n="Дядя Слава | Обучение", d="В киоск", b=[{"bk": 5, "bn": "Хорошо"}])
                elif raw[:1] == b"\x1b":
                    packet = parse_json_payload(raw[1:])
                    if packet["interface_id"] == 63:
                        replies.append(packet["json"]["bk"])
                        ui(63, c=1)
                        if transfer and len(replies) == 1:
                            land(CLIPS[3][1], CLIPS[3][2])
                            ui(39, o=1, mq=APPROACH_TASK)
                        else:
                            ui(39, o=1, mq=KIOSK_TASK)
            session._sender.reset_mock()
            if snapshots[-1]["tutorial_stage"] == 2:
                handle.terminate()

        session = player = None
        with tempfile.TemporaryDirectory() as directory, patch.object(BotAPI, "connect", connect), \
                patch.object(headless, "_load_scripts"), patch.object(headless, "close"), \
                patch("time.monotonic", new=lambda: 100 + ticks * 0.2), \
                patch.object(handle, "wait_loop", step), patch("socket.socket.connect", side_effect=AssertionError), \
                patch("socket.socket.sendto", side_effect=AssertionError):
            profile = Path(directory) / "account.json"
            profile.write_text(json.dumps(dict(ip="192.0.2.1", port=7777, nick="Test_Player", password="test-pass")))
            result = worker(profile, "existing", engine=ENGINE, source_story=source, handle=handle)
            final = json.loads(profile.with_name("status.json").read_text())
        self.assertEqual(result, 0, final.get("failure"))
        if missed > 1:
            self.assertEqual((len(presses), replies, final["tutorial_stage"]), (2, [], 0))
            return
        self.assertEqual(replies, [7, 5] if transfer else [7], final["tutorial_trace"][-8:])
        self.assertEqual(len(presses), len(replies) + missed)
        self.assertEqual(final["tutorial_stage"], 2)
        for (point, heading), (_, _, end, angle) in zip(presses[missed:], [clip, CLIPS[3]]):
            self.assertLessEqual(math.dist(point, end), ARRIVAL)
            self.assertAlmostEqual(heading, angle, places=2)
        self.assertTrue(any(station_at(start) in (s.get("spawn_approach") or "") and
                            (s.get("story_route") or {}).get("leg") == "spawn.walk" for s in snapshots))
        self.assertIsNone(final["spawn_approach"])

    def test_six_spawns_without_initial_task(self):
        for clip in CLIPS:
            with self.subTest(clip=clip[0]):
                self.play(clip)

    def test_first_task_and_npc_event_order(self):
        for first in ("early", "during", "empty", "hidden"):
            with self.subTest(first=first):
                self.play(CLIPS[0], first=first)

    def test_transfer_without_another_spawn_callback(self):
        for source in (True, False):
            for clip in (CLIPS[3], CLIPS[4]):
                with self.subTest(source=source, clip=clip[0]):
                    self.play(clip, transfer=True, source=source)

    def test_missing_dialog_allows_one_retry_and_no_fake_stage(self):
        self.play(CLIPS[2], missed=1)
        self.play(CLIPS[2], missed=2)
