"""Per-worker bridge between PyRakBR and the supplied 30-stage tutorial."""
from functools import lru_cache
from inspect import getclosurevars
import math
import os
import struct
import time
from queue import SimpleQueue, Empty
from threading import RLock

from samp.constants import RPC
from samp.interfaces import build_json_packet
from samp.packets import PacketBuilder, RPCBuilder
from samp.sync import PlayerSyncScheduler

from game_interaction import CONTEXT_INTERACTION, sync_standing
from story_routes import routes
from story_shop import COUNTER_REACH, MEDKIT_COUNTER, repair_counter
from .scripts import tutorial

STAGES = ("", "approach", "kiosk", "return_first", "parking", "enter_first", "start_engine",
          "drive_shop", "medkit_buy", "medkit_use", "exit_shop", "enter_style_car", "drive_style",
          "drive_fuel", "refuel", "leave_fuel", "canister", "enter_shop", "repair_buy",
          "exit_second_shop", "enter_second_car", "drive_arzamas", "drive_mine", "enter_mine",
          "uniform", "deliver_ore", "quit_mine", "exit_mine", "enter_return_car", "return_final", "gift")
COMMANDS = ("tutorial_pause", "tutorial_resume", "tutorial_pickup", "tutorial_interact")
RPC_EVENTS = {RPC.CREATE_PICKUP, RPC.DESTROY_PICKUP, RPC.SCR_DIALOG_BOX, RPC.SCR_SET_INTERIOR}
SCREENS = {2, 3, 10, 13, 28, 31, 33, 39, 63, 65, 73, 76, 87, 114, 127, 128}


# The relay creates callbacks and returns no state. Keep its file intact and
# expose the same live state to the standalone client's movement and status UI.
tutorial.load_car_route = lru_cache(maxsize=8)(tutorial.load_car_route)
_setup_lock = RLock()
_shared_times = {}


def bind_tutorial(host):
    with _setup_lock:
        os.environ["BRBYPASS_TUTORIAL"] = "1"
        tutorial.setup(host, host)
        bindings = getclosurevars(host.callbacks["OnPacketSAMPReceive"]).nonlocals
        # The ZIP builds these read-only indexes for every client. Share the
        # first set just like the immutable frames, leaving all cursors local.
        times = bindings["route_times"]
        if not _shared_times:
            _shared_times.update(times)
        times.update(_shared_times)
        return bindings["state"], bindings["routes"]


class StorySync(PlayerSyncScheduler):
    """One native sync per tick. The route supplies motion, the client owns the vehicle.

    Vehicle sync stays at the recorded-route rate while moving; when the
    fingerprint stops changing (waiting, cutscene, parked, story done) the
    engine scheduler backs the interval off instead of flooding packets.
    Motion or a fingerprint change resets the backoff immediately.
    """
    driver = None

    def __init__(self):
        super().__init__(rate_vehicle_min=0.025, rate_vehicle_max=0.025,
                         sync_idle_after_min=3.0, sync_idle_after_max=6.0,
                         sync_idle_backoff_factor_min=1.5, sync_idle_backoff_factor_max=2.0,
                         player_idle_interval_multiplier_min=4.0,
                         player_idle_interval_multiplier_max=8.0,
                         vehicle_idle_interval_multiplier_min=4.0,
                         vehicle_idle_interval_multiplier_max=8.0)

    def send_vehicle_sync(self):
        if self.driver:
            self.driver.advance()
        super().send_vehicle_sync()


class SourceStory:
    def __init__(self, api, transport, walk, actions, trace):
        self.api, self.transport, self.walk, self.actions = api, transport, walk, actions
        self.trace = trace
        self.guard = RLock()
        self.queue = SimpleQueue()
        self.callbacks = {}
        self.state, self.tracks = bind_tutorial(self)
        self.route_stage = None
        self.hired = False
        self.reward_credit = None
        self.repair_menu_requested = False
        self.repair_counter_step = False
        self.skip_sent = 0.0
        self.active = False
        self.last = None
        self.handled = set()
        self.kiosk = None
        self.status = "Дядя Слава · жду задание"
        self.legs = dict(routes())
        self.walk.legs = self.legs
        self.foot_return = False
        self.inventory_open = False

    def on(self, name, callback):
        self.callbacks[name] = callback

    def log(self, message):
        self.trace(message[:240])

    def command(self, name):
        if name not in COMMANDS:
            return False
        with self.guard:
            result = self.callbacks["OnCommand"](name, "")
            if name == "tutorial_pause":
                self.brake()
                self.walk.stop(self.api)
                self.transport.stop_return(self.api)
                if self.kiosk:
                    self.kiosk.stop(self.api)
            return result

    def screen(self, gui, data, stage=None):
        if gui == 3 and (data.get("items") or data.get("m") == 100000):
            # PyRakBR can expose the kiosk menu as a bare list of items.
            data = {"o": 1, "m": 100000, **data}
        if gui in SCREENS:
            self.queue.put(("OnPacketBRReceive", ({"screen": {"interface_id": gui, "json": data},
                                                  "stage": stage},)))

    def quest(self, text, key):
        stage = STAGES.index(key) if key in STAGES else None
        if stage:
            text = tutorial.GOALS[stage - 1]
        self.screen(39, {"o": 1, "mq": text}, stage)

    def rpc(self, rpc_id, payload):
        if rpc_id in RPC_EVENTS:
            self.queue.put(("OnRpcBRReceive", (rpc_id, payload)))

    def send_br_interface(self, gui, data, **delivery):
        if not self.api.session.connected:
            return False
        # The script requests reliable channel 0 for UI replies.
        sent = self.api.session.send_json(gui, data, packet_name="interface_tutorial_response")
        if gui == 10 and self.state["stage"] == 4 and data.get("r") == 1 and sent is not False:
            self.actions.parking_called = True
        if sent is not False:
            if gui == 10 and self.state["stage"] == 24 and data == {"r": 1, "i": "", "l": -1}:
                self.hired = True
            if gui == 13 and data == {"c": 13, "t": 0, "s": 71, "b": 0}:
                self.skip_sent = time.monotonic()
        return sent

    def send_br_rpc(self, rpc_id, payload):
        if not self.api.session.connected:
            return False
        if rpc_id == RPC.PICKED_UP_PICKUP:
            return self.api.SendPickup(struct.unpack("<I", payload)[0])
        if rpc_id != RPC.PICKED_UP_INTERACT:
            raise ValueError("unexpected tutorial interaction")
        if len(payload) == 4:
            return self.api.pickup_interact(struct.unpack("<I", payload)[0])
        packet = PacketBuilder.rpc(RPCBuilder.create(rpc_id, payload))
        self.api.session._sender.send(packet, rpc_name="picked_up_interact")

    def send_to_br(self, frame, **delivery):
        # Apply only the recorded controls, transform and velocity. Keep live
        # player health, vehicle ID, vehicle condition and equipment.
        player = self.api.session.players.bot
        if struct.unpack_from("<H", frame, 1)[0] != player.vehicle_id:
            return
        player.lr, player.ud, player.keys = struct.unpack_from("<HHH", frame, 3)
        player.quat_w, player.quat_x, player.quat_y, player.quat_z = struct.unpack_from("<4f", frame, 9)
        xyz = struct.unpack_from("<3f", frame, 25)
        player.update_vehicle_position(*xyz)
        player.update_vehicle_velocity(*struct.unpack_from("<3f", frame, 37))

    def brake(self):
        player = self.api.session.players.bot
        if self.transport.driving_assigned(self.api):
            player.reset_velocity()
            player.set_control_axes(0, 0)
            player.set_keys(0)

    def advance(self):
        with self.guard:
            s = self.state
            if (not self.active or s["paused"] or not self.transport.driving_assigned(self.api)
                    or self.api.getbotinterior() != 0 or self.api.getbottargetposition() is not None):
                return
            player = self.api.session.players.bot
            if s["skip_trip_due"]:
                self.brake()
                return
            if (self.skip_sent and not s["skip_trip_accepted"]):
                return
            if s["route_done"]:
                return
            stage = s["stage"]
            if stage in (20, 21, 22, 23):
                route = 22 if s["skip_trip_accepted"] else 20
            elif stage in (28, 29):
                route = 29 if s["skip_trip_accepted"] else 28
            else:
                route = stage
            if route in (22, 29) and not s["route_start"]:
                start = struct.unpack_from("<3f", self.tracks[route][0][1], 25)
                if time.monotonic() < s["skip_warp_due"] or math.dist(start, player.get_position()) > 8:
                    return
            was_driving = s["route_start"]
            used = self.callbacks["OnPacketSAMPReceive"]({"body": PacketBuilder.vehicle_sync(player)})
            if used:
                self.route_stage = route
            if not used and was_driving:
                self.brake()
            if s["route_done"]:
                self.brake()

    def snapshot(self):
        s = self.state
        key = self.route_stage
        if not key or s["route_index"] < 0 or not self.transport.driving_assigned(self.api):
            return None
        route = self.tracks[key]
        i = min(s["route_index"], len(route) - 1)
        return dict(leg="tutorial_" + str(key), index=i + 1, total=len(route),
                    goal=struct.unpack_from("<3f", route[-1][1], 25),
                    target=struct.unpack_from("<3f", route[min(i+1, len(route)-1)][1], 25))

    def money_added(self, amount, balance):
        if amount == 20_000 and type(balance) is int:
            self.queue.put(("reward_credit", (balance,)))

    def verified_reward(self):
        if self.state["final_reward_seen"] and self.reward_credit is not None:
            return {"amount": 20_000, "balance_after": self.reward_credit}
        return None

    def progress(self):
        n = self.state["stage"]
        return dict(stage=n, total=len(tutorial.GOALS), stage_id=STAGES[n],
                    next_task=tutorial.GOALS[n] if n < len(tutorial.GOALS) else None,
                    completed=self.verified_reward() is not None, allowed=bool(n),
                    blocked=None, unmapped=None if n else self.state["goal"])

    def _events(self):
        while True:
            try:
                name, args = self.queue.get_nowait()
            except Empty:
                break
            if name == "reward_credit":
                if self.state["stage"] == 30 and self.reward_credit is None:
                    self.reward_credit = args[0]
                continue
            try:
                if name == "OnPacketBRReceive":
                    screen = args[0]["screen"]
                    if screen["interface_id"] == 33 and "o" in screen["json"]:
                        self.inventory_open = screen["json"]["o"] == 1
                    stage = args[0].get("stage")
                    # Three quests have the same title. Supply the previous
                    # ordinal when resuming so the relay selects the right one.
                    if stage and stage != self.state["stage"] and tutorial.GOALS.count(tutorial.GOALS[stage - 1]) > 1:
                        self.state["stage"] = stage - 1
                        self.state["goal"] = ""
                    packet = build_json_packet(screen["interface_id"], screen["json"])
                    args = ({"body": packet},)
                self.callbacks[name](*args)
            except (TypeError, ValueError, OverflowError, KeyError, struct.error, EOFError, IndexError) as error:
                self.log(f"Сюжет · некорректное событие {name} · {type(error).__name__}")
        self.callbacks["OnPacketBRReceive"]({})

    def poll_events(self):
        """Process queued screens without moving.

        The quick-registration gate keeps the story idle until the game
        confirms the new account, but the script must still be able to
        skip the intro cinematic (gui 76) — otherwise the first quest
        never arrives and the gate never confirms.
        """
        with self.guard:
            self._events()

    def _interaction(self, stage):
        if stage in self.handled:
            return
        self.handled.add(stage)
        if stage in (3, 4, 29):
            self.command("tutorial_interact")
        elif stage in (8, 10, 16, 17, 18, 19, 24):
            if stage == 8:
                return  # The source arms cashier retries on the quest event.
            before = self.state["repeat_pickup_count"]
            self.command("tutorial_pickup")
            if self.state["repeat_pickup_count"] == before and stage != 18:
                self.api.pickup_interact(18)
        else:
            self.api.pickup_interact(18)

    def _walk_home(self):
        # The relay expected a human to walk when the vehicle was lost.
        if not self.foot_return:
            path = []
            for _, packet in self.tracks[29]:
                x, y, z = struct.unpack_from("<3f", packet, 25)
                p = (x, y, z + 0.8)
                if not path or math.dist(p, path[-1]) >= 1.8:
                    path.append(p)
            tail = self.legs["return_final.walk"]["points"]
            path.extend(tail)
            self.legs["return_final.walk"] = dict(points=path, finish="handoff",
                                                  pcap_seconds=[0.6*i for i in range(len(path))])
            self.walk.stop(self.api)
            self.walk.key = None
            self.foot_return = True

    def _vehicle(self, n):
        s = self.state
        if self.skip_sent and not s["skip_trip_accepted"]:
            if time.monotonic() - self.skip_sent > 15:
                return "Машина · сервер не подтвердил перенос за 15 с"
            return "Машина · жду подтверждения переноса"
        if s["skip_trip_due"]:
            return "Машина · полная остановка перед «Да»"
        if s["skip_trip_accepted"] and not s["route_start"]:
            return "Машина · жду новые координаты после переноса"
        if s["route_skip"]:
            return "Машина · жду подтверждения машины или начала следующего маршрута"
        if s["route_done"]:
            route = self.route_stage
            if ((route == 7 and n in (7, 8)) or (route == 15 and n in (15, 16))
                    or (route == 22 and n == 23) or (route == 29 and n == 29)):
                self.transport.exit(self.actions, self.api)
                return self.actions.status
            return "Машина · маршрут завершён, жду задание"
        return f"Машина · {tutorial.GOALS[n-1]} · ×1.25"

    def _open_repair_menu(self):
        state = self.state
        api = self.api
        # GetDialog returns the last dialog even after it was answered. The
        # script tracks fresh dialog packets received during stage 18.
        if (self.repair_menu_requested or state["repair_menu"] != "не получено"
                or state["repair_log_at"] or state["medkit_sent_at"]):
            return
        if not sync_standing(api, MEDKIT_COUNTER, COUNTER_REACH, inside=True):
            return
        # The recorded walk ends before the small step at the counter.
        # Reuse the next captured position before sending the interaction RPC.
        state["repeat_pickup"] = False
        counter_position = self.legs["exit_second_shop.walk"]["points"][0]
        if not self.repair_counter_step and math.dist(api.getbotposition(), counter_position) > 0.18:
            self.repair_counter_step = True
            api.MoveToCoord(*counter_position, mode="walk", stop_on_dialog=True, randomization=0,
                            coord_delay=0.2, accel_time=0, brake_time=0, completion_distance=0.05)
            self.log("[REPAIR] stage=18 · выполняю записанный шаг к кассе")
            return
        counter = repair_counter(api)
        if counter is None:
            self.repair_menu_requested = True
            self.log("[REPAIR] stage=18 · точка кассы неоднозначна, взаимодействие не отправлено")
            return
        pickup, position = counter
        if not sync_standing(api, position, COUNTER_REACH, inside=True):
            return
        target = CONTEXT_INTERACTION if pickup is None else pickup
        self.repair_menu_requested = True
        state["repair_menu"] = "жду ответ на взаимодействие с кассой"
        state["repair_log_at"] = time.monotonic() + 10
        api.pickup_interact(target)
        self.log(f"[REPAIR] stage=18 · отправлено взаимодействие с кассой, RPC 413 ID {target}")

    def tick(self, *, ready, frozen, kiosk, icons, labels, checkpoint, npc=False):
        with self.guard:
            s = self.state
            if not ready or s["paused"]:
                if self.active:
                    self.brake()
                    self.walk.stop(self.api)
                    self.transport.stop_return(self.api)
                self.active = False
                return "Сюжет · пауза" if s["paused"] else "Сюжет · жду управления"
            self._events()
            n = s["stage"]
            key = STAGES[n]
            if self.last != n:
                if self.kiosk and self.kiosk is not kiosk:
                    self.kiosk.stop(self.api)
                self.last, self.kiosk = n, kiosk
                if n == 18:
                    self.repair_menu_requested = False
                    self.repair_counter_step = False
                if n in (20, 28):
                    self.skip_sent = 0.0
                self.actions.enter(key)
                if n == 4:
                    self.transport.remember(self.api)
            api = self.api
            enabled = frozen is False and not npc and bool(n)
            if self.active and not enabled:
                self.brake()
            self.active = enabled
            if s["final_reward_seen"]:
                return ("Финальная награда получена" if self.verified_reward()
                        else "Подарок · жду зачисления 20 000 ₽")
            if n in (0, 1):
                return self.status
            if api.getbotsyncstate() == "onfoot" and n in (8, 18, 29):
                self.callbacks["OnPacketSAMPReceive"]({"body": PacketBuilder.player_sync(api.session.players.bot)})
            if not self.active:
                self.walk.stop(api)
                if self.kiosk:
                    self.kiosk.stop(api)
                return "Сюжет · жду разблокировки управления"
            if self.transport.driving_assigned(api):
                self.walk.stop(api)
                return self._vehicle(n)
            if api.getbotsyncstate() != "onfoot":
                return "Сюжет · жду место водителя"
            if n == 2 and kiosk:
                return kiosk.approach(api, icons, labels, checkpoint, True, time.monotonic())
            if n == 9:
                if not self.inventory_open and n not in self.handled:
                    self.handled.add(n)
                    api.open_inventory()
                return "Аптечка · жду применения" if self.inventory_open else "Аптечка · жду инвентарь"
            if n == 29 and s["lost_car_fallback"]:
                self._walk_home()
            if n == 7 and api.getbotinterior() != 0:
                return "24/7 · жду задание у кассы"
            if n in (5, 11, 12) or (n == 10 and api.getbotinterior() == 0):
                self.transport.enter(self.actions, api, key, checkpoint, icons)
                return self.actions.status
            if n == 30:
                return "Подарок · жду подтверждения награды"
            self.walk.tick(api, key, True, hired=self.hired)
            if self.walk.finish and not self.walk.transferred and not self.walk.awaiting_task:
                if n in (20, 28):
                    self.transport.enter(self.actions, api, key, checkpoint, icons)
                    return self.actions.status
                if not (n == 24 and self.hired) and self.walk.clock() - self.walk.arrived_at >= 0.3:
                    self._interaction(n)
                if n == 18:
                    self._open_repair_menu()
            return self.walk.status or tutorial.GOALS[n-1]
