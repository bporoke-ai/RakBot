"""Run with a cached PyRakBR client. All game and Telegram traffic stays disabled."""
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import classic_rakbot as rakbot
from slava_routes import ALTERNATE_SPAWN, ROUTES, SpawnApproach
from story_kiosk import KioskRun, PATH
from story_routes import INDOOR_LEGS, RecordedRoute, routes
from story_guard import MILESTONES
from story_drive import (CALL_GATE_INDEX, DRIVE_KEYS, LANDINGS, RIDE_STOPS, MINE_CALL_INDEX,
                         POINTS, VIDEO_SECONDS, SlavaDrive)
from story_gps import DRIVE_PATHS
from story_shop import MEDKIT_COUNTER, SECOND_DOOR, SHOP_EXIT
from story_station import PUMP
from story_styling import GARAGE

SHOP_CALL_POINT = POINTS["first_shop"][CALL_GATE_INDEX]


def check_movement(Bot):
    """Run actual movement steps, injecting only spawn, vehicle and world transfers."""
    from core import logger
    from logic import movement
    from samp.sync import PlayerSyncScheduler

    rakbot.configure_client_logging(logger)
    now = 100.0
    def clock():
        return now

    with (patch.object(Bot, "_load_scripts"), patch.object(Bot, "_start_window_title_updater"),
          patch("socket.socket.connect", side_effect=AssertionError),
          patch("socket.socket.sendto", side_effect=AssertionError),
          patch.object(movement, "time", SimpleNamespace(monotonic=clock, time=clock))):
        bot = Bot("192.0.2.1", nickname="Test_Demo", sync_scheduler=PlayerSyncScheduler(), fps=50)
        api = bot.api
        player = bot.session.players.bot

        def step():
            nonlocal now
            now += 0.2
            player.advance_movement_step()

        # Finish at the south-side conversation to start the kiosk walk.
        for spawn in (ALTERNATE_SPAWN, *sorted(ROUTES, key=lambda r: r.number == 4)):
            player.update_position(*spawn.spawn)
            approach = SpawnApproach(clock=clock)
            for _ in range(300):
                approach.tick(api, spawn=1, enabled=True)
                if approach.ready:
                    break
                step()
            assert approach.ready and math.dist(api.getbotposition(), spawn.goal) < 0.36, approach.status

        kiosk = KioskRun(api.getbotposition(), story=True)
        for _ in range(300):
            kiosk.approach(api, {}, [], None, True, now)
            if kiosk.standing_at:
                break
            step()
        assert kiosk.standing_at == PATH[-1], kiosk.status
        follow = RecordedRoute(clock=clock)
        player.set_onfoot()
        for key, leg in routes().items():
            stage, mode = key.split(".")
            assert mode == "walk"
            inside = key in INDOOR_LEGS
            if player.interior != inside or math.dist(api.getbotposition(), leg["points"][0]) > 4:
                player.update_position(*leg["points"][0])
            player.interior = int(inside)
            started = now
            jumps = []
            for _ in range(60 * len(leg["points"])):
                follow.tick(api, "uniform" if stage == "dig" else stage, True, hired=stage == "dig",
                            door_target=leg["points"][-1] if key in ("drive_shop.walk", "enter_shop.walk") else None)
                assert not follow.failed, (key, follow.status)
                if follow.finish:
                    break
                if api.getbottargetposition() is None:
                    assert now - started < leg.get("start_delay", 0), (key, follow.status, api.getbotposition())
                step()
                if key == "enter_second_car.walk" and player.keys == 40:
                    jumps.append(now - started)
            assert follow.finish == leg["finish"], (key, follow.status)
            assert math.dist(api.getbotposition(), leg["points"][-1]) <= 0.18, key
            if key == "enter_second_car.walk":
                assert len(jumps) == 2 and all(abs(t - ref) < .3 for t, ref in zip(jumps, (6.81, 8.82))), jumps
                assert abs(now - started - 11.17) < .3, now - started

        drive = SlavaDrive(clock=clock)
        player.interior = 0
        player.set_vehicle_state(17)
        for stage, legs in DRIVE_PATHS.items():
            first = POINTS[legs[0]][0]
            if math.dist(api.getbotposition(), first) > 4 or stage == "drive_fuel":
                player.update_position(*first)
            answered = False
            for key in legs:
                path = POINTS[key]
                started = now
                gate = {"first_shop": CALL_GATE_INDEX, "arzamas": MINE_CALL_INDEX}.get(key)
                if key == "home_park":
                    player.update_position(*path[0])
                for _ in range(300 * len(path)):
                    drive.tick(api, stage, True, True, answered=answered)
                    assert not drive.failed, (key, drive.index, drive.status, api.getbotposition())
                    if gate is not None and drive.index > gate and not answered:
                        assert api.getbottargetposition() is None
                        assert math.dist(api.getbotposition(), path[gate]) < 0.18
                        answered = True
                        continue
                    if drive.finish or (key == "home_road" and drive.index == len(path)):
                        break
                    if key == "mine_road" and drive.still_since is not None:
                        assert api.getbottargetposition() is None and player.get_velocity() == (0, 0, 0)
                        step()
                        continue
                    assert api.getbottargetposition() == path[drive.index], (key, drive.status, api.getbotposition())
                    step()
                    if key in VIDEO_SECONDS and api.getbottargetposition() is not None:
                        assert player.keys == DRIVE_KEYS[key][drive.index], (key, drive.index, player.keys)
                assert drive.key == key and drive.index == len(path), (key, drive.status, drive.index)
                assert math.dist(api.getbotposition(), path[-1]) <= 1.8, (key, api.getbotposition())
                if key in VIDEO_SECONDS:
                    duration = VIDEO_SECONDS[key][-1] - VIDEO_SECONDS[key][0]
                    if key == "mine_road":
                        duration += 2  # No banner. Continue via the tunnel after the bridge stop.
                    assert abs(now - started - duration) < .21, (key, now - started, duration)

        def drive_to_mine(drive, start, *, interrupt=False):
            for key, first in (("arzamas", start), ("mine_road", 1)):
                for index in range(first, len(POINTS[key])):
                    drive.tick(api, "drive_mine", True, True)
                    if key == "mine_road" and index == RIDE_STOPS[key] + 1:
                        for _ in range(11):
                            if api.getbottargetposition() is not None:
                                break
                            step()
                            drive.tick(api, "drive_mine", True, True)
                    assert not drive.failed and drive.key == key, (key, index, drive.status)
                    target = POINTS[key][index]
                    assert api.getbottargetposition() == target, (key, index, drive.status)
                    for tick in range(6):
                        step()
                        if interrupt and key == "arzamas" and index == 22 and tick == 1:
                            # Stop between sync updates at the second reported position.
                            assert math.dist(api.getbotposition(), (2322.85, -1760.77, 21.08)) < 0.05
                            stopped = player.coord_movement.handle_dialog("show_dialog")
                            assert stopped and stopped["movement_id"] == drive.move_id
                            assert api.getbottargetposition() is None
                            drive.tick(api, "drive_mine", True, True)
                            assert not drive.failed and drive.index == index, drive.status
                            assert api.getbottargetposition() == target
                            assert player.coord_movement.get_active()["coord_delay"] == stopped["coord_delay"]
                        if api.getbottargetposition() is None:
                            break
                    assert math.dist(api.getbotposition(), target) <= 0.18, (key, index)
            drive.tick(api, "drive_mine", True, True)
            assert drive.finish == "wait" and api.getbottargetposition() is None

        # Stage 20 reported on the station road without an active movement,
        # checkpoint or previous call state. Follow every remaining bend.
        player.update_position(2265.53, -1760.67, 21.03)
        drive = SlavaDrive(clock=clock)
        drive_to_mine(drive, 18, interrupt=True)

        # A vehicle correction does not clear PyRakBR's active movement. With
        # the old goal, 30 syncs from here led to (2490.86, -1764.92, 22.96).
        road = POINTS["arzamas"]
        player.update_position(*road[53])
        drive = SlavaDrive(clock=clock)
        drive.tick(api, "drive_mine", True, True)
        old = drive.move_id
        bot.session.players.process_packet({
            "type": "rpc", "parsed_payload": dict(state="set_vehicle_pos", vehicle_id=17,
                                                   x=2310.70, y=-1761.04, z=21.03)})
        assert api.getbottargetposition() == road[54]
        drive.tick(api, "drive_mine", True, True)
        assert player.coord_movement.get_result(old)["status"] == "cancelled"
        assert api.getbotposition() == (2310.70, -1761.04, 21.03)
        assert api.getbottargetposition() == road[21]
        drive_to_mine(drive, 21)
        print("PyRakBR movement OK", len(ROUTES), "spawns + alternate, kiosk,",
              len(routes()), "walks,", len(POINTS), "vehicle tracks + stage 20 recovery")


class StoryTrip:
    """Check worker navigation with local game events, a distant GPS pin and delayed exit HUDs.

    The motion scenarios run the pinned PyRakBR controller inside the worker.
    The two faster scenarios complete commands immediately. Purchases, calls
    and server position transfers are always local fixtures.
    """
    def __init__(self, emitter, state, *, early_boarding=False, motion=False, auto_canister=False,
                 recorded_return=False, recover_repair=False):
        self.motion = motion
        self.auto_canister = auto_canister
        self.recover_repair = recover_repair
        self.recorded_return = recorded_return
        self.answered_at = self.board_task_at = self.board_request_at = None
        self.driver_at = None
        self.return_steps = []
        self.station_paid = None
        self.early_boarding = early_boarding
        self.events = emitter
        self.state = state
        self.seat = 0
        self.interior = 0
        self.dialog = None
        self.car = dict(vehicle_id=9, model_id=1, rotation=4.252855, **dict(zip("xyz", POINTS["first_shop"][0])))
        self.fleet = {}
        self.parking = (2308.2, -1920.1, 21.04) if early_boarding else POINTS["first_shop"][-1]
        self.garage = GARAGE if early_boarding else POINTS["styling"][-1]
        self.pickups = {}
        self.engine_commands = [] if early_boarding else ["/e"]
        self.guide_count = int(not early_boarding)
        self.rides = []
        self.offered = set()
        self.arrival_tick = {}
        self.moves = {key: [] for key in POINTS}
        self.calls = set()
        self.mine_reply_tick = None
        self.mine_landing_tick = None
        self.bridge_echo_tick = None
        self.mine_stop_tick = None
        self.mine_door_tick = None
        self.auto_mine_entry = False
        self.inv_opened = None
        self.hint_opened = None
        self.hud_restored = False
        self.used_at = None
        self.exit_start = None
        self.drive_call = False
        self.instruction = False
        self.progress = False
        self.repair_guide_closed = False
        self.repair_menu_at = None
        self.repair_arrived_at = self.repair_request_at = None
        self.counter_ids = [1000, 1007] if recover_repair else [1000] if auto_canister else []
        self.repair_hint_at = None
        self.repair_door_at = None
        self.lines = iter(("Алло! Ну что там, жить будешь?", "Слушай, раз уж я тебе свою",
                           "Сгоняй в сервис и освежи ей краску."))
        self.lines_sent = 0
        self.paint_opened = self.painted = self.station_called = False
        self.next_line = 4
        self.stage = None
        self.done = False

    def task(self, key):
        self.stage = key
        task = next(m["task"] for m in MILESTONES if m["id"] == key)
        self.ui(39, o=1, mq=task)

    def move(self, *xyz, mode, **kwargs):
        assert mode == ("vehicle" if self.seat else "walk")
        if self.seat:
            drive_stage = {"enter_second_car": "drive_arzamas", "enter_mine": "drive_mine"}
            paths = DRIVE_PATHS[drive_stage.get(self.stage, self.stage)]
            key = paths[-1] if paths[0] in self.rides else paths[0]
            assert xyz in POINTS[key] or (key == "first_shop" and xyz == self.parking) or (
                key == "styling" and xyz == self.garage), (key, xyz)
            assert kwargs["stop_on_dialog"]
            if key in VIDEO_SECONDS:
                index = POINTS[key].index(xyz)
                assert kwargs["movement_keys_mode"] == f"always:{DRIVE_KEYS[key][index]}"
                assert kwargs["randomization"] == 0 and 0 < kwargs["coord_delay"] <= 10
                if key == "arzamas" and index > MINE_CALL_INDEX:
                    assert self.sent(65)[5:] == [{"t": 2, "b": 1}]
                if key == "mine_road" and self.mine_reply_tick is not None:
                    assert self.mine_landing_tick is not None
                    assert self.state["ticks"] - self.mine_landing_tick >= 12
            else:
                assert "coord_delay" not in kwargs and "movement_keys_mode" not in kwargs
            if key == "arzamas" and not self.moves[key]:
                assert self.stage == "enter_second_car" and self.sent(65)[4:] == [{"t": 2, "b": 1}]
                assert xyz == (2200.78, -1786.24, 20.98)
            assert math.dist(xyz, self.state["position"]) <= (96 if key in ("first_shop", "styling") else 36)
            self.moves[key].append(xyz)
        elif self.stage == "enter_first":
            assert xyz == tuple(self.car[k] for k in "xyz")
            assert 5 < math.dist(xyz, self.state["position"]) <= 40
        elif self.stage in ("exit_shop", "enter_style_car", "drive_style") and not self.interior:
            assert self.answered_at is not None and len(self.sent(114)) == 1
            assert kwargs["stop_on_dialog"] and kwargs["randomization"] == 0
            if not self.return_steps:
                assert 0.7 <= (self.state["ticks"] - self.answered_at) * .25 <= 1
            self.return_steps.append(xyz)
            if self.recorded_return:
                expected = [(2305.3218, -1914.6523, 21.8525), (2305.6541, -1916.7057, 21.8525)]
                assert math.dist(xyz, expected[len(self.return_steps) - 1]) < 0.01, xyz
        else:
            assert math.dist(xyz, self.state["position"]) <= 5, (self.stage, xyz, self.state["position"])
        if self.motion:
            return self.engine_move(*xyz, mode=mode, **kwargs)
        self.state["position"] = xyz
        self.player.reset_velocity()
        return self.state["ticks"] + 1

    def board(self, key, seat_id=0, switch_state_after=3.0):
        assert seat_id == 0 and key in (0, 9)
        assert self.stage != "exit_shop"
        if self.stage == "enter_second_car":
            assert self.at("enter_second_car.walk") and switch_state_after == 2.29
        if self.stage in ("enter_style_car", "drive_style"):
            assert len(self.return_steps) == 2 and len(self.sent(114)) == 4
            assert math.dist(self.state["position"], self.return_steps[-1]) <= 0.18
            assert math.dist(self.state["position"], self.parking) <= 3
            assert self.board_request_at is None and abs(switch_state_after - 3.164) < 0.01
            self.board_request_at = self.state["ticks"]
            if self.recorded_return:
                assert self.stage == "enter_style_car" and self.board_task_at is not None
                assert 0.5 <= (self.board_request_at - self.board_task_at) * .25 <= 0.75
                self.driver_at = self.board_request_at * .25 + switch_state_after
                return True
        if not key and self.stage == "enter_mine":
            assert self.at("mine_road") and self.state["ticks"] - self.mine_stop_tick >= 12
            assert self.player.get_velocity() == (0, 0, 0)
        if not key and self.stage == "drive_shop":
            assert math.dist(self.state["position"], self.parking) < 0.18
        self.seat = key
        if key:
            if self.motion:
                self.player.set_vehicle_state(key, seat_id=0)
            else:
                self.state["position"] = tuple(self.car[k] for k in "xyz")
        else:
            self.car.update(zip("xyz", self.state["position"]))
            self.player.set_onfoot()
        return True

    def start(self, api):
        self.api = api
        self.player = api.session.players.bot
        self.engine_move = api.MoveToCoord
        api.getbotsyncstate = lambda: "vehicle" if self.seat else "onfoot"
        api.getbotinterior = lambda: self.interior
        api.getbotvehicle = lambda: dict(vehicle_id=9 if self.driver_at else self.seat, seat_id=0)
        api.getallvehicles = lambda: self.fleet
        api.getvehicle = self.fleet.get
        api.getallpickups = lambda: self.pickups
        # The tutorial HUD still shows 200 at the 500-ruble canister prompt.
        api.getbotmoney = lambda: 200 if self.auto_canister else 1200
        # Exercise the pinned client's actual pickup methods (including their
        # None return value), with an in-memory sender instead of a connection.
        api.session._sender = Mock()
        api.SendPickup = Mock(wraps=api.SendPickup)
        api.inventory_action = Mock(side_effect=AssertionError)
        api.getall3dtextlabels = lambda: {
            1: dict(text="Дядя Слава", attached_player_id=65535, attached_vehicle_id=65535,
                    **dict(zip("xyz", ROUTES[3].goal)))}
        api.setbotvehicle = self.board
        api.MoveToCoord = self.move
        api.sendchat = Mock(return_value=True)
        api.send_notification_response = Mock()
        api.GetDialog = lambda: self.dialog
        if self.auto_canister:
            # Run the pinned client's actual row/text encoding against local chat and sender.
            api.session.chat.get_last_dialog = api.GetDialog
            api.SendDialogResponse = Mock(wraps=api.SendDialogResponse)
        else:
            api.SendDialogResponse = Mock(return_value=True)
        api.pickup_interact = Mock(wraps=api.pickup_interact)
        api.session.players.bot.frozen = False
        api.session.sync.enabled = True
        api.session.sync.send_player_sync = Mock(return_value=True)
        self.state["position"] = routes()["parking.walk"]["points"][0]
        self.player.update_position(*self.state["position"])
        for key in ("approach", "kiosk", "return_first", "parking"):
            self.task(key)

    def at(self, key):
        stop = POINTS[key][-1] if key in POINTS else routes()[key]["points"][-1]
        return math.dist(self.state["position"], stop) <= 0.18

    def transfer(self, interior, leg):
        self.interior = interior
        self.events.emit("OnSetInterior", self.api, interior)
        self.state["position"] = routes()[leg]["points"][0] if isinstance(leg, str) else leg
        self.player.update_position(*self.state["position"])
        self.events.emit("OnSetPosition", self.api, *self.state["position"])

    def vehicle_position(self, vehicle_id, xyz):
        """Apply a vehicle-only correction through the pinned client's actual dispatcher."""
        import struct
        from samp.constants import RPC
        from samp.packets import PacketBuilder, RPCBuilder

        payload = struct.pack("<Hfff", vehicle_id, *xyz)
        packet = PacketBuilder.rpc(RPCBuilder.create(RPC.SCR_SET_VEHICLE_POS, payload))
        self.api.session.handler.process_packet({"type": "packet", "data": packet})
        self.state["position"] = self.player.get_position()

    def ui(self, interface, **data):
        # Use the same parser and the same event order as PyRakBR.
        from samp.interfaces import build_json_packet, parse_json_payload
        parsed = parse_json_payload(build_json_packet(interface, data)[1:])
        self.api.session.json_ui.handle(parsed)
        self.events.emit("onReceiveJSON", self.api, interface, parsed["json"], key=interface)

    def sent(self, interface):
        return [c.args[1] for c in self.api.session.send_json.call_args_list if c.args[0] == interface]

    def shop_step(self):
        api = self.api
        commands = [c.args[0] for c in api.sendchat.call_args_list]
        if self.stage == "medkit_buy":
            if commands == self.engine_commands + ["/buy"] and not self.dialog:
                self.dialog = dict(dialog_id=5, dialog_style=2, dialog_title="Магазин 24/7",
                                   dialog_info="1. Телефон\n2. Аптечка", dialog_button1="Купить")
            elif api.SendDialogResponse.call_count == 2:
                api.SendDialogResponse.assert_called_with(r=1, l=1)
                self.dialog = None
                self.hint_opened = self.state["ticks"]
                self.ui(39, c=1)
                self.ui(87, o=1, id=22)
                self.task("medkit_use")
        elif self.stage == "medkit_use" and "/inv" in commands:
            assert commands == self.engine_commands + ["/buy", "/inv"]
            assert self.sent(87) == [{"c": 1}] * (1 + self.guide_count)
            if self.inv_opened is None:
                assert 1.2 <= (self.state["ticks"] - self.hint_opened) * .25 <= 1.75
                self.inv_opened = self.state["ticks"]
                self.ui(39, c=1)
                self.ui(33, o=1, i=0, it=[58, 1, 0, 0, 0, 22, 1, 7, 0, 0])
            elif self.sent(33):
                slot = 0 if self.early_boarding else 7
                delay = (self.state["ticks"] - self.inv_opened) * .25
                assert 1.8 <= delay <= 2.5, delay
                assert self.sent(33) == [{"t": 19, "ga": 22, "s": slot, "os": slot}]
                api.session.send_json.assert_called_with(
                    33, self.sent(33)[0], packet_name="interface_medkit_use")
                api.inventory_action.assert_not_called()
                self.used_at = self.state["ticks"]
                # Exercise updates on either side of the new task. There is
                # no matching inventory close event after using the medkit.
                if not self.early_boarding:
                    self.ui(33, t=19, i=22)
                    self.ui(13, o=1, t=3, i="Вы использовали аптечку. Здоровье пополнено на 60 единиц.")
                else:
                    self.state["position"] = (1546.37, 415.74, 1001.04)
                    self.player.update_position(*self.state["position"])
                    self.events.emit("OnSetPosition", api, *self.state["position"])
                self.exit_start = self.state["position"]
                self.task("exit_shop")
                self.ui(13, o=1, t=3, b=0, s=-1, i="Цель изменена")
            elif self.early_boarding:
                if self.state["ticks"] - self.inv_opened == 4 and not self.pickups:
                    self.ui(33, t=23)
                    self.inv_opened = self.state["ticks"]
                    self.pickups[200] = dict(model_id=1314, spawn_type=23, **dict(zip("xyz", MEDKIT_COUNTER)))
                if self.pickups:
                    self.ui(33, o=1, i=0, it=[22, 1, 0, None, ""])
        elif self.stage == "exit_shop" and self.interior:
            elapsed = self.state["ticks"] - self.used_at
            assert len(self.sent(33)) == 1
            if self.early_boarding and elapsed == 8:
                # A delayed non-personal window must not prompt a second
                # use, a forced close or a permanent pause at the counter.
                self.ui(33, o=1, i=1)
            if elapsed < 26:  # 6.5 seconds at 4 ticks per second
                assert self.state["position"] == self.exit_start and not api.SendPickup.called
                if elapsed == 4:
                    self.pickups[733] = dict(model_id=19132, spawn_type=23, **dict(zip("xyz", SHOP_EXIT)))
            # The call can appear at the door before the interior changes.
            # Even repeated notifications must yield just one answer outside.
            if self.early_boarding and api.SendPickup.call_count == 1:
                self.ui(65, o=1, t=2, h="Дядя Слава", b="Ответить")
            assert len(self.sent(65)) == 1
            if api.SendPickup.call_count == 2:
                assert [c.args[0] for c in api.SendPickup.call_args_list] == [733, 733]
                assert math.dist(self.state["position"], SHOP_EXIT) < 0.18
                self.pickups.clear()
                self.transfer(0, (2307.3645, -1912.1227, 21.8525))
                if self.recorded_return:
                    # The SUV is streamed again after the interior transfer.
                    self.car.update(x=2307.6055, y=-1917.1482, z=21.8525)
                self.ui(39, c=1)
                if not self.early_boarding:
                    self.ui(65, o=1, t=2, h="Дядя Слава", b="Ответить")
        elif self.stage in ("exit_shop", "enter_style_car") and len(self.sent(65)) == 2:
            assert self.sent(65)[1] == {"t": 2, "b": 1}
            if self.answered_at is None:
                # The worker sent the reply immediately before the simulated sleep.
                self.answered_at = self.state["ticks"] - 1
            if len(self.sent(114)) == 1 + self.lines_sent and self.lines_sent < 3:
                self.ui(114, o=1, t="Дядя Слава: " + next(self.lines), d=(5, 7, 8)[self.lines_sent])
                self.lines_sent += 1
                if self.early_boarding and self.lines_sent == 1:
                    self.stage = "enter_style_car"
                    self.ui(39, o=1, mq="Сядьте в автомобиль")
            if self.sent(114) == [{"c": 1}] * 4:
                if self.recorded_return:
                    assert not self.moves["styling"]
                    if self.board_task_at is None:
                        assert self.seat == 0 and self.stage == "exit_shop"
                        assert math.dist(self.state["position"], (2305.6541, -1916.7057, 21.8525)) < 0.18
                        self.board_task_at = self.state["ticks"]
                        self.stage = "enter_style_car"
                        self.events.emit("onSetMapIcon", api, 0, (2307.6223, -1917.3745, 21.8525), 85, 0)
                        self.ui(39, o=1, mq="Сесть в автомобиль")
                    elif self.driver_at and self.state["ticks"] * .25 >= self.driver_at:
                        self.driver_at = None
                        self.seat = 9
                        self.player.set_vehicle_state(9, seat_id=0)
                        self.player.update_position(2307.6055, -1917.1506, 21.0364)
                        self.state["position"] = self.player.get_position()
                        self.ui(39, c=1)
                        self.task("drive_style")
                elif self.early_boarding and self.seat:
                    self.task("drive_style")
                    self.events.emit("onSetMapIcon", api, 1, self.garage, 85, 0)
                elif not self.early_boarding:
                    assert self.seat == 0
                    self.task("drive_style")

    def show_dialog(self, title, info, first, second="", style=0, dialog_id=15):
        self.dialog = dict(dialog_id=dialog_id, dialog_style=style, dialog_title=title,
                           dialog_info=info, dialog_button1=first, dialog_button2=second)
        if self.recover_repair and self.stage == "repair_buy":
            # The list reached GetDialog but the show callback was missed.
            self.dialog["updated_at"] = self.state["ticks"] * .25
            return
        if self.auto_canister:
            # Run the actual stop-on-dialog handler before the worker callback.
            from samp.constants import RPC
            self.api.session.handler._handle_by_type(dict(type="rpc", rpc_id=RPC.SCR_DIALOG_BOX,
                                                         parsed_payload=dict(self.dialog, state="show_dialog")))
        else:
            self.events.emit("onShowDialog", self.api, dialog_id, style, title, info, first, second)

    def conversation(self, start, lines, durations=None):
        count = len(self.sent(114))
        if count >= start + len(lines):
            return True
        if count == self.next_line:
            self.ui(114, o=1, t="Дядя Слава: " + lines[count - start],
                    d=durations[count - start] if durations else 1)
            self.next_line += 1
        return False

    def styling_step(self):
        if not self.seat:
            return
        if not self.conversation(4, ("Цвет посолидней подбери", "Мокрый асфальт", "У молодежи модный")):
            return
        if not self.paint_opened and math.dist(self.state["position"], self.garage) <= 0.18:
            self.paint_opened = True
            self.ui(13, o=1, i="Прогресс сохранён", t=3, s=-1, b=0)
            self.ui(28, o=1, m=200, n="Нива", w=0, s=485, j=0)
            self.interior = 1
            self.events.emit("OnSetInterior", self.api, 1)
        elif not self.painted and self.sent(28):
            assert self.sent(28) == [{"d": "FF000000", "m": 0, "t": 1}]
            self.painted = True
            self.ui(28, c=1)
            self.ui(65, o=1, t=5, h="Дядя Слава", b="Ответить")
            self.transfer(0, POINTS["fuel"][0])
        elif self.painted and len(self.sent(65)) == 3:
            assert self.sent(65)[-1] == {"t": 5, "b": 1}
            if self.conversation(7, ("Алло! Блин, я же совсем забыл!", "Там в “ласточке” бензина",
                                     "Срочно езжай на заправку")):
                self.task("drive_fuel")
                self.ui(87, o=1, id=2)

    def station_step(self):
        api = self.api
        if self.stage == "drive_fuel" and self.at("fuel"):
            assert len(self.sent(87)) == 2 + self.guide_count
            self.ui(2, o=1, r=1, v=1, m=112, ma=[25]*5,
                    h="Рекомендуемый тип топлива: [color=#ffc700]95[/color]")
            self.task("refuel")
        elif self.stage == "refuel" and self.sent(2):
            assert self.sent(2) == [{"f": 1, "t": 0, "v": 5}]
            self.task("leave_fuel")
        elif self.stage == "leave_fuel" and self.at("pull_out"):
            kind = 2 if self.auto_canister else 7
            if not self.station_called:
                self.station_called = True
                self.ui(39, c=1)
                self.ui(65, o=1, t=kind, h="Дядя Слава", b="Ответить",
                        s="Нажмите 'Ответить' для ответа на звонок дяди Славы.")
            elif len(self.sent(65)) == 4:
                assert self.sent(65)[-1] == {"t": kind, "b": 1}
                if self.conversation(10, ("Алло! Ну что, на месте?", "Тогда канистру прикупи",
                                          "А, и ремонтный набор не забудь"), durations=(7, 5, 6)):
                    assert self.seat == 0 and api.SendPickup.call_count == 2
                    if self.auto_canister:
                        self.pickups[2048] = dict(model_id=1239, spawn_type=23, **dict(zip("xyz", PUMP)))
                    else:
                        self.pickups[811] = dict(model_id=1650, spawn_type=23, **dict(zip("xyz", PUMP)))
                    self.task("canister")
        elif self.stage == "canister":
            distance = math.dist(self.state["position"], PUMP)
            if self.auto_canister:
                assert api.SendPickup.call_count == 2
                # The game can stop the walk before reaching the old 1.5 m limit.
                if distance > 2:
                    return
                self.pickups[2048]["model_id"] = 1650
            elif api.SendPickup.call_count == 3:
                api.SendPickup.assert_called_with(811)
                assert distance <= 0.18
            else:
                return
            if not self.dialog:
                if self.auto_canister:
                    assert 1.5 < distance <= 2 and api.getbottargetposition() is not None
                self.show_dialog("{FFCD00}Покупка канистры",
                                 "{FFFFFF}Канистра на этой заправке стоит 500 руб\nВы хотите купить ее?",
                                 "Да", "Нет", dialog_id=0)
                assert api.getbottargetposition() is None
            elif api.SendDialogResponse.call_count == 3:
                api.SendDialogResponse.assert_called_with(r=1, l=0, i="")
                if self.auto_canister:
                    assert self.sent(10)[-1] == {"r": 1, "l": 0, "i": ""}
                    if self.station_paid is None:
                        self.station_paid = self.state["ticks"], self.state["position"]
                    tick, stop = self.station_paid
                    assert api.getbottargetposition() is None and self.state["position"] == stop
                    if self.state["ticks"] - tick < 3:
                        return
                self.dialog = None
                self.pickups.clear()
                door = 2048 if self.auto_canister else 901
                self.pickups[door] = dict(model_id=19132, spawn_type=23, **dict(zip("xyz", SECOND_DOOR)))
                self.ui(39, c=1)
                self.task("enter_shop")

    def late_call(self, kind, start, lines, durations=None):
        # Both calls on the way to the mine have the same wire type.
        call_type = 2 if kind in (8, 9) else kind
        if kind not in self.calls:
            self.calls.add(kind)
            self.call_start = len(self.sent(65))
            if kind in (8, 9):
                self.ui(39, c=1)
            self.ui(65, o=1, h="Дядя Слава", t=call_type, b="Ответить",
                    s="Нажмите 'Ответить' для ответа на звонок дяди Славы.")
        elif len(self.sent(65)) > self.call_start:
            assert self.sent(65)[self.call_start:] == [{"t": call_type, "b": 1}]
            return self.conversation(start, lines, durations)
        return False

    def ride(self, key):
        assert self.seat
        count = len(self.rides)
        if key not in self.offered:
            self.ui(13, o=1, t=5, s=71, b=0, d=10, i="Хочешь пропустить поездку?", k="Да")
            self.offered.add(key)
        replies = [data for data in self.sent(13) if data.get("s") == 71]
        stopped = (math.dist(self.state["position"], POINTS[key][RIDE_STOPS[key]]) <= 0.18
                   and self.api.getbottargetposition() is None and self.player.get_velocity() == (0, 0, 0))
        if stopped:
            self.arrival_tick.setdefault(key, self.state["ticks"])
        if len(replies) != count:
            assert stopped and self.state["ticks"] - self.arrival_tick[key] >= 4
            assert len(replies) == count + 1
            assert replies[-1] == {"b": 0, "s": 71, "t": 0}
            assert not any(c.kwargs.get("notification_s") == 71
                           for c in self.api.send_notification_response.call_args_list)
            self.rides.append(key)
            self.ui(13, c=1, b=0)
            if key == "mine_road":
                self.mine_reply_tick = self.state["ticks"]
            else:
                after, landing = LANDINGS[key]
                self.transfer(0, POINTS[after][landing])

    def step(self):
        api = self.api
        # Before the mine, only parking and a cashier without a streamed
        # pickup use the context button. All other targets have their own IDs.
        mine_interactions = api.pickup_interact.call_count - (1 if self.auto_canister else 2)
        if self.auto_mine_entry:
            # Automatic entry replaces the first context interaction.
            mine_interactions += 1
        if self.motion:
            self.player.advance_movement_step()
            self.state["position"] = self.player.get_position()
        if self.stage == "parking" and api.pickup_interact.called:
            assert self.at("parking.walk")
            if not self.dialog:
                self.dialog = dict(dialog_id=8, dialog_style=5 if self.early_boarding else 2,
                                   dialog_title="Вызов транспорта",
                                   dialog_info=("Номер\tНазвание\tСтоимость\n1\tЛасточка дяди Славы\tБесплатно"
                                                if self.early_boarding else "Ласточка дяди Славы\tБесплатно"),
                                   dialog_button1="Выбрать", dialog_button2="")
            elif api.SendDialogResponse.called:
                self.dialog = None
                self.fleet[9] = self.car
                if self.guide_count:
                    self.ui(87, o=1, id=21)
                self.task("enter_first")
        elif self.stage == "enter_first" and self.seat and self.engine_commands:
            assert self.sent(87) == [{"c": 1}]
            self.stage = "start_engine"
            self.ui(39, o=1, mq="Заведите двигатель автомобиля")
        elif (self.stage == "enter_first" and self.seat) or (self.stage == "start_engine" and api.sendchat.called):
            self.task("drive_shop")
            self.events.emit("OnSetRaceCheckpoint", api, 0, POINTS["first_shop"][-1],
                             (0, 0, 0), 2)
        elif self.stage == "drive_shop":
            at_call = (math.dist(self.state["position"], SHOP_CALL_POINT) < 0.5
                       if self.early_boarding else self.state["position"][0] < 2240)
            if self.recorded_return:
                # The first call interrupts an unfinished leg 8.8 m before point 22.
                at_call = math.dist(self.state["position"], SHOP_CALL_POINT) <= 9
            if not self.drive_call and at_call:
                self.drive_call = True
                self.ui(39, c=1)
                self.ui(65, o=1, t=3, h="Дядя Слава", b="Ответить")
            elif self.sent(65) and not self.instruction:
                assert self.sent(65) == [{"t": 3, "b": 1}]
                self.instruction = True
                self.ui(114, o=1, d=1, t="Дядя Слава: Алло! Аккуратней там за рулём, чтоб ни царапины!")
            elif self.sent(114) and not self.hud_restored:
                self.hud_restored = True
                self.task("drive_shop")
                if self.early_boarding:
                    self.events.emit("onSetMapIcon", api, 1, self.parking, 85, 0)
            elif self.at("drive_shop.walk"):
                assert [c.args[0] for c in api.sendchat.call_args_list] == self.engine_commands
                assert self.sent(114) == [{"c": 1}]
                if not self.progress:
                    self.progress = True
                    self.ui(13, o=1, i="Прогресс сохранён", t=3, s=-1, b=7)
                elif self.sent(13) == [{"b": 7, "s": -1, "t": 1}]:
                    self.transfer(1, "medkit_buy.walk")
                    self.task("medkit_buy")
        elif self.stage in ("medkit_buy", "medkit_use", "exit_shop", "enter_style_car"):
            self.shop_step()
        elif self.stage == "drive_style":
            self.styling_step()
        elif self.stage in ("drive_fuel", "refuel", "leave_fuel", "canister"):
            self.station_step()
        elif self.stage == "enter_shop" and api.SendPickup.call_count == (3 if self.auto_canister else 4):
            api.SendPickup.assert_called_with(2048 if self.auto_canister else 901)
            assert self.at("enter_shop.walk")
            self.pickups.clear()
            if self.auto_canister:
                self.pickups[1000] = dict(model_id=1314, spawn_type=23, x=1547.13, y=414.244, z=1001.04)
            self.pickups_at_entry = api.SendPickup.call_count
            api.pickup_interact.assert_called_once_with(18)
            api.session._sender.send.reset_mock()
            api.getall3dtextlabels = lambda: {}
            self.transfer(1, "repair_buy.walk")
            self.task("repair_buy")
        elif self.stage == "repair_buy":
            # Only the first store used /buy. No 3D label is required here.
            assert [c.args[0] for c in api.sendchat.call_args_list] == self.engine_commands + ["/buy", "/inv"]
            pickups = [c.args[0] for c in api.SendPickup.call_args_list[self.pickups_at_entry:]]
            buttons = [c.args[0] for c in api.pickup_interact.call_args_list[1:]]
            assert pickups == self.counter_ids[:len(pickups)], pickups
            assert not buttons or (not self.counter_ids and buttons == [18]), buttons
            if self.repair_arrived_at is None and self.at("repair_buy.walk") and api.getbottargetposition() is None:
                self.repair_arrived_at = self.state["ticks"]
            if not pickups and not buttons:
                return
            if self.repair_request_at is None:
                self.repair_request_at = self.state["ticks"] - 1
                assert self.repair_arrived_at is not None
                wait = (self.repair_request_at - self.repair_arrived_at) * .25
                assert 3.15 <= wait < 3.4, wait
            if not self.dialog:
                if self.auto_canister:
                    elapsed = (self.state["ticks"] - self.repair_request_at) * .25
                    if elapsed < 1.75:
                        return
                    assert math.dist(self.state["position"], routes()["exit_second_shop.walk"]["points"][0]) < .05
                    if self.recover_repair:
                        # The first pickup produced no menu. The server
                        # replaces it while a guide covers the counter.
                        if elapsed == 1.75:
                            self.pickups[1007] = self.pickups.pop(1000)
                            self.ui(87, o=1, id=25)
                            self.ui(87, o=1, id=25)
                            self.ui(13, o=1, i="Цель изменена", t=3, s=-1, b=9)
                        if len(pickups) == 1:
                            return
                        assert 5 <= elapsed - .25 < 5.25, elapsed
                        assert self.sent(87) == [{"c": 1}] * (3 + self.guide_count)
                        assert self.sent(13)[-1] == {"b": 9, "s": -1, "t": 1}
                        self.ui(87, o=1, id=25, page=1)
                        self.guide_count += 2
                # In the recovery case the guide covers the new list for
                # one worker tick. Time the selection from the first view.
                self.repair_menu_at = self.state["ticks"] + int(self.recover_repair)
                if self.auto_canister:
                    assert pickups == self.counter_ids
                    self.show_dialog("{0099FF}Магазин 24/7",
                                     "{FFF000}1. Фейерверки\t{00CC00}50000 руб\n2. Аптечка\t{00CC00}300 руб\n"
                                     "3. Букет цветов\t{00CC00}150 руб\n4. Трость\t{00CC00}600 руб\n"
                                     "5. Лотерейный билет\t{00CC00}400 руб\n6. Ремонтный набор\t{00CC00}790 руб",
                                     "Купить", style=4, dialog_id=0)
                else:
                    self.show_dialog("Магазин 24/7", "Название\tЦена\nАптечка\t300 руб\nРемонтный набор\t790 руб",
                                     "Купить", style=5)
            elif self.recover_repair and self.state["ticks"] == self.repair_menu_at + 1:
                # The same page will appear again after buying, without a
                # separate server acknowledgment of this first close.
                self.ui(87, o=1, id=24)
                self.guide_count += 1
            elif api.SendDialogResponse.call_count == 4:
                # The worker sends before the fixture advances its clock.
                assert 5.63 <= (self.state["ticks"] - 1 - self.repair_menu_at) * .25 < 5.88
                assert pickups == self.counter_ids
                assert buttons == ([] if self.counter_ids else [18])
                requests = [c.kwargs.get("rpc_name") for c in api.session._sender.send.call_args_list]
                assert requests == (["picked_up_pickup"] * len(pickups) if pickups else ["picked_up_interact"])
                assert len(self.sent(87)) == 2 + self.guide_count
                self.repair_hint_at = self.state["ticks"]
                api.SendDialogResponse.assert_called_with(r=1, l=5 if self.auto_canister else 1)
                if self.auto_canister:
                    assert self.sent(10)[-1] == {"r": 1, "l": 5, "i": "6. Ремонтный набор"}
                self.dialog = None
                self.pickups[996] = dict(model_id=19132, spawn_type=23, **dict(zip("xyz", SHOP_EXIT)))
                self.task("exit_second_shop")
                self.ui(87, o=1, id=24)
        elif self.stage == "exit_second_shop" and self.interior and not self.repair_guide_closed:
            assert math.dist(self.state["position"], routes()["exit_second_shop.walk"]["points"][0]) < .4
            if len(self.sent(87)) == 3 + self.guide_count:
                assert 2.64 <= (self.state["ticks"] - 1 - self.repair_hint_at) * .25 < 2.89
                if not self.auto_canister:
                    self.ui(87, c=1, id=24)
                self.repair_guide_closed = True
        elif self.stage == "exit_second_shop" and self.interior and math.dist(self.state["position"], SHOP_EXIT) <= .1:
            if self.repair_door_at is None:
                self.repair_door_at = self.state["ticks"]
            elapsed = (self.state["ticks"] - self.repair_door_at) * .25
            before_exit = self.pickups_at_entry + len(self.counter_ids)
            if self.recorded_return:
                # Automatic transfer before the fallback request.
                assert api.SendPickup.call_count == before_exit
                if elapsed < 1:
                    return
            else:
                if api.SendPickup.call_count == before_exit:
                    return
                assert 2.1 <= elapsed < 3, elapsed
                assert api.SendPickup.call_count == before_exit + 1
                api.SendPickup.assert_called_with(996)
            assert api.SendDialogResponse.call_count == 4 and mine_interactions == 0
            assert [c.args[0] for c in api.sendchat.call_args_list] == self.engine_commands + ["/buy", "/inv"]
            assert self.sent(87) == [{"c": 1}] * (3 + self.guide_count)
            assert math.dist(self.state["position"], SHOP_EXIT) <= 0.18
            self.pickups.clear()
            api.getall3dtextlabels = lambda: {
                1: dict(text="Дядя Слава", attached_player_id=65535, attached_vehicle_id=65535,
                        **dict(zip("xyz", ROUTES[3].goal)))}
            self.transfer(0, "enter_second_car.walk")
        elif self.stage == "exit_second_shop" and (self.at("enter_second_car.walk") or
                (self.auto_canister and not self.interior and self.state["position"][0] < 2239)):
            self.task("enter_second_car")
        elif self.stage == "enter_second_car" and self.seat:
            if self.late_call(8, 13, ("Алло! Слушай, а как у тебя с деньгами?",
                                     "Вот что, если хочешь заработать"), (8, 7)):
                self.task("drive_arzamas")
        elif self.stage == "drive_arzamas" and (9 in self.calls or math.dist(
                self.state["position"], POINTS["arzamas"][MINE_CALL_INDEX]) < 0.18):
            done = self.late_call(9, 15, ("Алло! Там на шахте мой приятель работает",
                                         "Если что, он тебя всегда пристроит", "Хороший бригадир"), (4, 4, 5))
            if done and self.at("arzamas"):
                self.task("drive_mine")
        elif self.stage == "drive_mine":
            if "mine_road" not in self.rides and self.state["position"][1] > -1255:
                self.ride("mine_road")
            if self.mine_reply_tick is not None:
                elapsed = self.state["ticks"] - self.mine_reply_tick
                if elapsed == 8:
                    self.transfer(0, (2433.94, 1704.53, 13.92))
                if elapsed == 12:
                    self.mine_landing_tick = self.state["ticks"]
                    self.transfer(0, POINTS["mine_road"][LANDINGS["mine_road"][1]])
                if self.motion and self.mine_landing_tick is not None:
                    road = POINTS["mine_road"]
                    first = road[LANDINGS["mine_road"][1] + 1]
                    if self.bridge_echo_tick is None and api.getbottargetposition() == first:
                        self.bridge_echo_tick = self.state["ticks"]
                        bridge = road[RIDE_STOPS["mine_road"] - 2]
                        if self.auto_canister:
                            self.vehicle_position(self.seat + 1, bridge)
                            assert api.getbottargetposition() == first
                            self.vehicle_position(self.seat, bridge)
                            assert math.dist(self.state["position"], bridge) < 0.01
                        else:
                            self.transfer(0, bridge)
                        assert api.getbottargetposition() is None
                    elif self.bridge_echo_tick is not None and self.state["ticks"] - self.bridge_echo_tick == 3:
                        assert api.getbottargetposition() is None
                        self.transfer(0, first)
            if math.dist(self.state["position"], POINTS["mine_road"][-3]) <= 0.18:
                assert not self.motion or self.bridge_echo_tick is not None
                assert self.rides == ["mine_road"]
                self.ui(13, o=1, t=5, s=71, b=0, d=10, i="Хочешь пропустить поездку?", k="Да")
                self.task("enter_mine")
        elif self.stage == "enter_mine" and self.seat and self.at("mine_road"):
            if self.mine_stop_tick is None:
                self.mine_stop_tick = self.state["ticks"]
        elif self.stage == "enter_mine" and self.at("enter_mine.walk"):
            if self.mine_door_tick is None:
                self.mine_door_tick = self.state["ticks"]
            waited = self.state["ticks"] - self.mine_door_tick
            if self.early_boarding:
                assert mine_interactions == 0
                if waited < 2:
                    return
                self.auto_mine_entry = True
            elif not mine_interactions:
                return
            else:
                assert mine_interactions == 1 and waited >= 4
            self.transfer(3, "uniform.walk")
            self.task("uniform")
        elif self.stage == "uniform" and self.at("uniform.walk") and mine_interactions == 2:
            if api.SendDialogResponse.call_count == 4:
                self.dialog = dict(dialog_id=9, dialog_style=0, dialog_title="Работа шахтера",
                                   dialog_info="Вы хотите устроиться на работу шахтера?",
                                   dialog_button1="Да", dialog_button2="Нет")
            else:
                self.dialog = None
        elif self.stage == "uniform" and self.at("dig.walk"):
            self.task("deliver_ore")
        elif self.stage == "deliver_ore" and self.at("deliver_ore.walk") and mine_interactions == 3:
            self.task("quit_mine")
        elif self.stage == "quit_mine" and self.at("quit_mine.walk") and mine_interactions == 4:
            self.task("exit_mine")
        elif self.stage == "exit_mine" and self.interior and mine_interactions == 5:
            assert self.at("exit_mine.walk")
            self.transfer(0, "enter_return_car.walk")
        elif self.stage == "exit_mine" and self.at("enter_return_car.walk"):
            if self.late_call(10, 18, ("Алло! Ну как, ручонки с коленками", "Ладно, возвращайся")):
                self.task("enter_return_car")
        elif self.stage == "enter_return_car" and self.seat:
            if self.late_call(11, 20, ("Алло! Учти, что работы у нас разной много", "Да и где потратить заработанное",
                                       "Хочешь тебе — машина")):
                self.task("return_final")
        elif (self.stage == "return_final" and "home_road" not in self.rides
              and self.state["position"][0] >= 2704):
            self.ride("home_road")
        elif self.stage == "return_final" and mine_interactions == 6:
            assert self.seat == 0 and self.at("return_final.walk")
            assert self.rides == ["mine_road", "home_road"]
            assert len(self.sent(65)) == 8 and len(self.sent(114)) == 23
            for key, path in POINTS.items():
                expected = list(path[1:])
                if key == "mine_road":
                    expected = list(path[1:RIDE_STOPS[key]+1] + path[LANDINGS[key][1]+1:])
                if self.recorded_return and key == "first_shop":
                    # Resume the same target once after stopping for the call.
                    expected.insert(CALL_GATE_INDEX, SHOP_CALL_POINT)
                if self.early_boarding:
                    if key == "first_shop":
                        expected.append(self.parking)
                    if key == "styling":
                        expected = [path[0], *expected[:-1], self.garage]
                assert self.moves[key] == expected, (key, len(self.moves[key]), len(expected),
                                                    [path.index(p) if p in path else p for p in self.moves[key]])
            self.done = True
        if self.done or self.state["ticks"] >= (12000 if self.motion else 2200):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)


def check_join(Bot, ip, port, nick):
    """Run the pinned client's join builder and reject handler without a socket."""
    from samp.api import BotAPI
    from samp.constants import RPC
    from samp.packets import PacketBuilder, RPCBuilder
    from samp.parsers import parse_packet

    def connect(api):
        session = api.session
        assert (session.server_ip, session.server_port) == (ip, port)
        session.connected = True
        with patch.object(session.protocol, "send_with_header") as send:
            session.send_rpc_client_join()
        packet = send.call_args.args[0]
        parsed = parse_packet(packet)
        assert parsed["rpc_id"] == RPC.CLIENT_JOIN
        name = nick.encode("ascii")
        assert parsed["payload"] == bytes.fromhex("864a8b6b016b06000000") + bytes([len(name)]) + name
        session.protocol.on_send_packet(b"", {"entries": [{"original_payload": packet}]})
        reject = PacketBuilder.rpc(RPCBuilder.create(RPC.CONNECTION_REJECTED, b"\x01"))
        session.handler.process_packet({"type": "packet", "data": reject})
        session._emit_callback("onHandshakeFailed", "init_game", "no INIT_GAME", session.server_ip,
                               session.server_port)
        session.connected = False
        return False

    with (tempfile.TemporaryDirectory() as d, patch.object(rakbot, "DATA", Path(d)),
          patch.object(BotAPI, "connect", connect), patch.object(Bot, "_load_scripts"),
          patch.object(Bot, "close"), patch("socket.socket.connect", side_effect=AssertionError),
          patch("socket.socket.sendto", side_effect=AssertionError)):
        profile = rakbot.get_profile(ip, port, nick)
        assert rakbot.worker(profile, "existing") == 1
        info = json.loads(profile.with_name("status.json").read_text())
        assert info["state"] == "connection_rejected", info["failure"]
        assert info["failure"]["stage"] == "CONNECTION_REJECTED"
        assert info["failure"]["reason"].startswith("1:")
        assert any("CLIENT_JOIN отправлен" in line for line in info["events"])
    print("join OK")


def check(case):
    sys.path.insert(0, os.environ.get("RAKBOT_TEST_ENGINE", str(rakbot.ENGINE)))
    from bot import Bot
    if case == "join":
        return check_join(Bot, "80.66.82.170", 5125, "Test_Demo")
    if case == "join_other":
        return check_join(Bot, "192.0.2.1", 7777, "Test_Other")
    if case == "routes":
        return check_movement(Bot)
    from samp.api import BotAPI
    from samp.interfaces import InterfaceID
    from logic.events import emitter

    state = {"ticks": 0, "position": ROUTES[0].spawn, "responses": [], "next": None}
    quick = case in ("new", "new_taken", "registration_conflict")
    source = case == "source" or quick
    registering = quick or case in ("auto", "taken")
    invalid = case in ("taken", "new_taken", "registration_required", "registration_conflict")
    trip = (StoryTrip(emitter, state, early_boarding=case not in ("trip", "trip_return"),
                      motion=case in ("trip_motion", "trip_canister", "trip_return", "trip_repair"),
                      auto_canister=case in ("trip_canister", "trip_repair"), recorded_return=case == "trip_return",
                      recover_repair=case == "trip_repair")
            if case in ("trip", "trip_early", "trip_motion", "trip_canister", "trip_return", "trip_repair") else None)
    south = case == "south"
    if south:
        state["position"] = ROUTES[3].spawn

    def connect(api):
        state["api"] = api
        session = api.session
        session.connected = True
        session.send_json = Mock(return_value=True)
        if source:
            def source_reply(gui, data, **kwargs):
                if gui == 63:
                    state["responses"].append(data["bk"])
                    state["next"] = "kiosk"
                return True
            session.send_json.side_effect = source_reply
        registration = session.registration

        def server(message):
            registration.handle(dict(interface_id=InterfaceID.AUTH, json=message))

        if quick:
            assert not registration.config.auto_login
            # A stale spawn event before registration must not confirm this account.
            emitter.emit("onSpawn", api)
        server({"o": 1, "r": int(trip is not None or case in ("taken", "new_taken", "existing", "south", "source"))})
        if case == "registration_conflict":
            assert registration.status()["queued"] == 1
            server({"o": 1, "r": 1})
        if invalid:
            registration.next_send = 0
            registration.tick()
            session.send_json.assert_not_called()
            return True
        assert registration.state == ("registering" if registering else "logging_in")
        for _ in range(8):
            registration.next_send = 0
            registration.tick()
            if registration.pending:
                server({"t": 0})
            if registration.state in ("submitted", "authenticated"):
                break
        assert registration.state == ("submitted" if registering else "authenticated")
        api.getbotposition = lambda: state["position"]
        api.getbotsyncstate = lambda: "onfoot"
        if not (trip and trip.motion):
            api.getbottargetposition = lambda: None
        api.getbotinterior = lambda: 0
        api.getall3dtextlabels = lambda: {
            1: dict(text="Дядя Слава", attached_player_id=65535, attached_vehicle_id=65535,
                    **dict(zip("xyz", ROUTES[3 if south or state["responses"] else 0].goal)))}
        if not trip:
            api.MoveToCoord = lambda *p, **kw: state.update(position=p) or 1
        def npc_pickup(_):
            # Only the first two interactions are Slava. The third one is
            # the kiosk and must not create another NPC conversation.
            answered = len(state["responses"])
            if answered < 2:
                state["next"] = ("intro", "training")[answered]
            return True
        if not trip:
            api.pickup_interact = npc_pickup
        api.send_npc_dialog_response = lambda key: (
            state["responses"].append(key) or state.update(next="move" if key == 7 else "kiosk"))
        api.sendchat = Mock(side_effect=AssertionError)
        api.GetFreeReward = Mock(return_value=True)
        if not quick:
            emitter.emit("onSpawn", api)
            emitter.emit("OnFreeze", api, False)
        if trip:
            trip.start(api)
        return True

    def step(_):
        api = state["api"]
        state["ticks"] += 1
        if case == "new" and state["ticks"] <= 3:
            info = json.loads(profile.with_name("status.json").read_text())
            assert info["state"] == "registration_pending" and not info["account_confirmed"]
            assert profile.is_file() and not account.exists()
            assert not state["responses"] and state["position"] == ROUTES[0].spawn
            if state["ticks"] == 3:
                emitter.emit("onSpawn", api)
                emitter.emit("OnFreeze", api, False)
            return
        if trip:
            try:
                return trip.step()
            except Exception as error:
                state["trip_error"] = error
                raise
        action = state["next"]
        state["next"] = None
        if action == "intro":
            emitter.emit("onNpcDialog", api, "Дядя Слава", "Начнём?", 42,
                         [{"key": 7, "text": "Продолжить"}, {"key": 8, "text": "Отказаться"}])
        elif action == "move":
            state["position"] = ROUTES[3].spawn
            emitter.emit("OnSetPosition", api, *state["position"])
            emitter.emit("onQuestTask", api, MILESTONES[0]["task"])
        elif action == "training":
            emitter.emit("onNpcDialog", api, "Дядя Слава | Обучение", "Текст", 42, [{"key": 11, "text": "Хорошо"}])
            if source:
                emitter.emit("onReceiveJSON", api, 63, {"t": 1, "b": [{"bk": 11}]}, key=63)
        elif action == "kiosk":
            emitter.emit("onQuestTask", api, MILESTONES[1]["task"])
            if source:
                emitter.emit("onReceiveJSON", api, 3, {"o": 1, "m": 100000}, key=3)
        if south and state["ticks"] == 22:
            # Inject later HUD captions to check callback wiring, without simulating a successful trip.
            for stage in MILESTONES[2:]:
                emitter.emit("onQuestTask", api, stage["task"])
            emitter.emit("DonatMenuOpen", api, 0, 0, False, [], 0)
        if south and state["ticks"] == 24:
            emitter.emit("onNotification", api, "Ты успешно завершил стартовое обучение!", "", False)
        if state["ticks"] >= (60 if source else 26):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    clock = SimpleNamespace(**vars(rakbot.time))
    clock.sleep = step
    clock.monotonic = lambda: state["ticks"] * 0.25
    with (tempfile.TemporaryDirectory() as d, patch.object(rakbot, "DATA", Path(d)),
          patch.object(Bot, "_start_window_title_updater"),
          patch("logic.movement.time", clock), patch("story_transport.time", clock), patch.object(rakbot, "time", clock),
          patch("story_actions.time", clock), patch("story_interfaces.time", clock),
          patch("story_shop.time", clock), patch("story_medkit.time", clock),
          patch("slava_source.classic_driver.time", clock), patch("slava_source.scripts.classic_tutorial.time", clock),
          patch.object(BotAPI, "connect", connect), patch.object(BotAPI, "is_connected", return_value=True),
          patch.object(Bot, "_load_scripts"), patch.object(Bot, "close"),
          patch("socket.socket.connect", side_effect=AssertionError),
          patch("socket.socket.sendto", side_effect=AssertionError)):
        account = rakbot.profile_path("192.0.2.1", 7777, "Test_Demo")
        if case != "new":
            old = rakbot.get_profile("192.0.2.1", 7777, "Test_Demo").read_bytes()
        profile = rakbot.get_profile("192.0.2.1", 7777, "Test_Demo", pending=True)
        expected = profile.read_bytes()
        # Legacy fixtures assert the old, sampled waypoints. Exercise the new
        # default in its own worker, with the full BRTR drive in check_source.py.
        result = rakbot.worker(profile, "auto" if registering else "existing", True,
                               source_story=source, quick=quick)
        if "trip_error" in state:
            raise state["trip_error"]
        info = json.loads(profile.with_name("status.json").read_text())
        assert not profile.exists()
        if invalid:
            assert result == 1 and info["state"] == ("nickname_taken" if case in ("taken", "new_taken") else case)
            assert account.read_bytes() == old
        else:
            assert result == 0 and info["account_confirmed"], info["failure"]
            assert account.read_bytes() == expected
            assert json.loads(expected)["password"] not in json.dumps(info)
            if trip:
                assert trip.done, (trip.stage, state["position"], info["story_action_status"], info["tutorial_trace"][-4:])
                print(case, "including medkit, auto-close, calls, canister, repair kit and return to Slava OK")
                return
            assert state["responses"] == [7, 11], info["tutorial_trace"][-12:]
            state["api"].sendchat.assert_not_called()
            if source:
                assert info["story_source"] and info["story_progress"]["total"] == 30
                assert [c.args[1] for c in state["api"].session.send_json.call_args_list
                        if c.args[0] == 3] == [dict(t=1, r=8)], info["tutorial_trace"][-10:]
            if south:
                state["api"].GetFreeReward.assert_called_once_with()
                assert info["story_progress"]["completed"]
            else:
                assert info["story_progress"]["stage_id"] == "kiosk"
        print(case, "OK")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for variant in ("join", "join_other", "existing", "auto", "taken", "registration_required", "south", "routes", "source",
                        "new", "new_taken", "registration_conflict",
                        "trip", "trip_early", "trip_motion", "trip_canister", "trip_return", "trip_repair"):
            subprocess.run([sys.executable, __file__, variant], check=True, timeout=15)
        subprocess.run([sys.executable, str(ROOT / "tests/check_source.py")], check=True, timeout=30)
    else:
        check(sys.argv[1])
