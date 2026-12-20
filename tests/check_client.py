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

import rakbot
from slava_routes import ALTERNATE_SPAWN, ROUTES, SpawnApproach
from story_kiosk import KioskRun, PATH
from story_routes import INDOOR_LEGS, RecordedRoute, routes
from story_guard import MILESTONES


def check_movement(Bot):
    """Run actual movement steps, injecting only spawn, vehicle and world transfers."""
    from logic import movement
    from samp.sync import PlayerSyncScheduler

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
        previous = "kiosk.walk"
        for key, leg in routes().items():
            stage, mode = key.split(".")
            # For adjacent walks, the ramp and the fuel stop, keep the actual
            # end position. The garage and doors transfer the player in game.
            inside = key in INDOOR_LEGS
            if (previous.split(".")[1] != mode or player.interior != inside
                    or key == "drive_fuel.vehicle"):
                player.update_position(*leg["points"][0])
            player.interior = int(inside)
            if mode == "vehicle":
                player.set_vehicle_state(17)
            else:
                player.set_onfoot()
            for _ in range(60 * len(leg["points"])):
                follow.tick(api, "uniform" if stage == "dig" else stage, True, (17, 1),
                            hired=stage == "dig",
                            door_target=leg["points"][-1] if key in ("drive_shop.walk", "enter_shop.walk") else None)
                assert not follow.failed, (key, follow.status)
                if follow.finish:
                    break
                assert api.getbottargetposition() is not None, (key, follow.status, api.getbotposition())
                step()
            assert follow.finish == leg["finish"], (key, follow.status)
            assert math.dist(api.getbotposition(), leg["points"][-1]) <= 0.18, key
            previous = key
        print("PyRakBR movement OK", len(ROUTES), "spawns + alternate, kiosk,", len(routes()), "story legs")


class StoryTrip:
    """Check worker navigation with local game events, a distant GPS pin and delayed exit HUDs.

    Commands arrive instantly here. The separate movement test exercises
    the PyRakBR motion controller. Purchases and quest results are fixtures.
    """
    def __init__(self, emitter, state):
        self.events = emitter
        self.state = state
        self.seat = 0
        self.interior = 0
        self.dialog = None
        self.car = dict(vehicle_id=9, model_id=1, **dict(zip("xyz", routes()["drive_shop.vehicle"]["points"][0])))
        self.fleet = {}
        self.stage = None
        self.done = False

    def task(self, key):
        self.stage = key
        task = next(m["task"] for m in MILESTONES if m["id"] == key)
        self.events.emit("onQuestTask", self.api, task)

    def move(self, *xyz, mode, **kwargs):
        assert mode == ("vehicle" if self.seat else "walk")
        assert math.dist(xyz, self.state["position"]) <= (11 if self.seat else 5)
        self.state["position"] = xyz
        return self.state["ticks"] + 1

    def board(self, key, seat_id=0):
        assert seat_id == 0 and key in (0, 9)
        self.seat = key
        if key:
            self.state["position"] = tuple(self.car[k] for k in "xyz")
        else:
            self.car.update(zip("xyz", self.state["position"]))
        return True

    def start(self, api):
        self.api = api
        api.getbotsyncstate = lambda: "vehicle" if self.seat else "onfoot"
        api.getbotinterior = lambda: self.interior
        api.getbotvehicle = lambda: dict(vehicle_id=self.seat, seat_id=0)
        api.getallvehicles = lambda: self.fleet
        api.getvehicle = self.fleet.get
        api.getall3dtextlabels = lambda: {
            1: dict(text="Дядя Слава", attached_player_id=65535, attached_vehicle_id=65535,
                    **dict(zip("xyz", ROUTES[3].goal)))}
        api.setbotvehicle = self.board
        api.MoveToCoord = self.move
        api.sendchat = Mock(return_value=True)
        api.GetDialog = lambda: self.dialog
        api.SendDialogResponse = Mock(return_value=True)
        api.pickup_interact = Mock(return_value=True)
        api.session.players.bot.frozen = False
        api.session.sync.enabled = True
        api.session.sync.send_player_sync = Mock(return_value=True)
        self.state["position"] = routes()["parking.walk"]["points"][0]
        for key in ("approach", "kiosk", "return_first", "parking"):
            self.task(key)

    def at(self, key):
        return math.dist(self.state["position"], routes()[key]["points"][-1]) <= 0.18

    def transfer(self, interior, leg):
        self.interior = interior
        self.events.emit("OnSetInterior", self.api, interior)
        self.state["position"] = routes()[leg]["points"][0]
        self.events.emit("OnSetPosition", self.api, *self.state["position"])

    def step(self):
        api = self.api
        if self.stage == "parking" and api.pickup_interact.called:
            assert self.at("parking.walk")
            if not self.dialog:
                self.dialog = dict(dialog_id=8, dialog_style=2, dialog_title="Вызов транспорта",
                                   dialog_info="1. Ласточка дяди Славы Бесплатно Вызвать",
                                   dialog_button1="Выбрать", dialog_button2="")
            elif api.SendDialogResponse.called:
                self.dialog = None
                self.fleet[9] = self.car
                self.task("enter_first")
        elif self.stage == "enter_first" and self.seat:
            self.task("drive_shop")
            self.events.emit("OnSetRaceCheckpoint", api, 0, routes()["drive_shop.vehicle"]["points"][-1],
                             (0, 0, 0), 2)
        elif self.stage == "drive_shop" and self.at("drive_shop.walk"):
            api.sendchat.assert_called_once_with("/e")
            self.transfer(1, "medkit_buy.walk")
            self.task("medkit_buy")
        elif self.stage == "medkit_buy" and self.at("medkit_buy.walk"):
            # The inventory is tested separately. Supply both server tasks.
            self.task("medkit_use")
            self.task("exit_shop")
        elif self.stage == "exit_shop" and self.interior and self.at("exit_shop.walk"):
            self.transfer(0, "drive_style.walk")
        elif self.stage == "exit_shop" and self.at("drive_style.walk"):
            assert self.seat == 0
            self.task("drive_style")
        elif self.stage == "drive_style" and self.at("drive_style.vehicle"):
            self.transfer(0, "drive_fuel.vehicle")
            self.task("drive_fuel")
        elif self.stage == "drive_fuel" and self.at("drive_fuel.vehicle"):
            self.task("refuel")
            self.task("leave_fuel")
        elif self.stage == "leave_fuel" and self.at("canister.walk"):
            assert self.seat == 0
            api.pickup_interact.assert_called_once()
            self.task("canister")
        elif self.stage == "canister" and api.pickup_interact.call_count == 2:
            self.task("enter_shop")
        elif self.stage == "enter_shop" and self.at("enter_shop.walk"):
            self.transfer(1, "repair_buy.walk")
            self.task("repair_buy")
        elif self.stage == "repair_buy" and self.at("repair_buy.walk"):
            self.task("exit_second_shop")
        elif self.stage == "exit_second_shop" and self.interior and self.at("exit_second_shop.walk"):
            self.transfer(0, "enter_second_car.walk")
        elif self.stage == "exit_second_shop" and self.at("enter_second_car.walk"):
            self.task("enter_second_car")
        elif self.stage == "enter_second_car" and self.seat:
            self.task("drive_arzamas")
        elif self.stage == "drive_arzamas" and self.at("drive_arzamas.vehicle"):
            self.task("drive_mine")
        elif self.stage == "drive_mine" and self.at("drive_mine.vehicle"):
            self.task("enter_mine")
        elif self.stage == "enter_mine" and self.at("enter_mine.walk") and api.pickup_interact.call_count == 3:
            self.transfer(3, "uniform.walk")
            self.task("uniform")
        elif self.stage == "uniform" and self.at("uniform.walk") and api.pickup_interact.call_count == 4:
            if api.SendDialogResponse.call_count == 1:
                self.dialog = dict(dialog_id=9, dialog_style=0, dialog_title="Работа шахтера",
                                   dialog_info="Вы хотите устроиться на работу шахтера?",
                                   dialog_button1="Да", dialog_button2="Нет")
            else:
                self.dialog = None
        elif self.stage == "uniform" and self.at("dig.walk"):
            self.task("deliver_ore")
        elif self.stage == "deliver_ore" and self.at("deliver_ore.walk") and api.pickup_interact.call_count == 5:
            self.task("quit_mine")
        elif self.stage == "quit_mine" and self.at("quit_mine.walk") and api.pickup_interact.call_count == 6:
            self.task("exit_mine")
        elif self.stage == "exit_mine" and self.interior and api.pickup_interact.call_count == 7:
            assert self.at("exit_mine.walk")
            self.transfer(0, "enter_return_car.walk")
        elif self.stage == "exit_mine" and self.at("enter_return_car.walk"):
            self.task("enter_return_car")
        elif self.stage == "enter_return_car" and self.seat:
            self.task("return_final")
        elif self.stage == "return_final" and api.pickup_interact.call_count == 8:
            assert self.seat == 0 and self.at("return_final.walk")
            self.done = True
        if self.done or self.state["ticks"] >= 2200:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)


def check(case):
    sys.path.insert(0, os.environ.get("RAKBOT_TEST_ENGINE", str(rakbot.ENGINE)))
    from bot import Bot
    if case == "routes":
        return check_movement(Bot)
    from samp.api import BotAPI
    from samp.interfaces import InterfaceID
    from logic.events import emitter

    state = {"ticks": 0, "position": ROUTES[0].spawn, "responses": [], "next": None}
    registering = case in ("auto", "taken")
    invalid = case in ("taken", "registration_required")
    trip = StoryTrip(emitter, state) if case == "trip" else None
    south = case == "south"
    if south:
        state["position"] = ROUTES[3].spawn

    def connect(api):
        state["api"] = api
        session = api.session
        session.connected = True
        session.send_json = Mock(return_value=True)
        registration = session.registration

        def server(message):
            registration.handle(dict(interface_id=InterfaceID.AUTH, json=message))

        server({"o": 1, "r": int(case in ("taken", "existing", "south", "trip"))})
        if invalid:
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
        api.getbottargetposition = lambda: None
        api.getbotinterior = lambda: 0
        api.getall3dtextlabels = lambda: {
            1: dict(text="Дядя Слава", attached_player_id=65535, attached_vehicle_id=65535,
                    **dict(zip("xyz", ROUTES[3 if south or state["responses"] else 0].goal)))}
        api.MoveToCoord = lambda *p, **kw: state.update(position=p) or 1
        api.pickup_interact = lambda n: state.update(next="intro" if not state["responses"] else "training")
        api.send_npc_dialog_response = lambda key: (
            state["responses"].append(key) or state.update(next="move" if key == 7 else "kiosk"))
        api.sendchat = Mock(side_effect=AssertionError)
        api.GetFreeReward = Mock(return_value=True)
        emitter.emit("onSpawn", api)
        emitter.emit("OnFreeze", api, False)
        if trip:
            trip.start(api)
        return True

    def step(_):
        api = state["api"]
        state["ticks"] += 1
        if trip:
            return trip.step()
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
        elif action == "kiosk":
            emitter.emit("onQuestTask", api, MILESTONES[1]["task"])
        if south and state["ticks"] == 22:
            # Inject later HUD captions to check callback wiring, without simulating a successful trip.
            for stage in MILESTONES[2:]:
                emitter.emit("onQuestTask", api, stage["task"])
            emitter.emit("DonatMenuOpen", api, 0, 0, False, [], 0)
        if south and state["ticks"] == 24:
            emitter.emit("onNotification", api, "Ты успешно завершил стартовое обучение!", "", False)
        if state["ticks"] >= 26:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    clock = SimpleNamespace(**vars(rakbot.time))
    clock.sleep = step
    clock.monotonic = lambda: state["ticks"] * 0.25
    with (tempfile.TemporaryDirectory() as d, patch.object(rakbot, "DATA", Path(d)),
          patch.object(Bot, "_start_window_title_updater"),
          patch("story_transport.time", clock), patch.object(rakbot, "time", clock),
          patch.object(BotAPI, "connect", connect), patch.object(BotAPI, "is_connected", return_value=True),
          patch.object(Bot, "_load_scripts"), patch.object(Bot, "close"),
          patch("socket.socket.connect", side_effect=AssertionError),
          patch("socket.socket.sendto", side_effect=AssertionError)):
        account = rakbot.get_profile("192.0.2.1", 7777, "Test_Demo")
        old = account.read_bytes()
        profile = rakbot.get_profile("192.0.2.1", 7777, "Test_Demo", pending=True)
        expected = profile.read_bytes()
        result = rakbot.worker(profile, "auto" if registering else "existing", True)
        info = json.loads(profile.with_name("status.json").read_text())
        assert not profile.exists()
        if invalid:
            assert result == 1 and info["state"] == ("nickname_taken" if case == "taken" else case)
            assert account.read_bytes() == old
        else:
            assert result == 0 and info["account_confirmed"], info["failure"]
            assert account.read_bytes() == expected
            assert json.loads(expected)["password"] not in json.dumps(info)
            if trip:
                assert trip.done, (trip.stage, state["position"], info["story_action_status"], info["tutorial_trace"][-4:])
                print("worker navigation from parking through both shops, fuel, mine and back to Slava OK")
                return
            assert state["responses"] == [7, 11], info["tutorial_trace"][-12:]
            state["api"].sendchat.assert_not_called()
            if south:
                state["api"].GetFreeReward.assert_called_once_with()
                assert info["story_progress"]["completed"]
            else:
                assert info["story_progress"]["stage_id"] == "kiosk"
        print(case, "OK")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for variant in ("existing", "auto", "taken", "registration_required", "south", "routes", "trip"):
            subprocess.run([sys.executable, __file__, variant], check=True, timeout=15)
    else:
        check(sys.argv[1])
