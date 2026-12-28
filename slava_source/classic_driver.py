"""Per-worker bridge between PyRakBR and the supplied 30-stage tutorial."""
import math
import struct
import time
from queue import SimpleQueue, Empty
from threading import RLock

from samp.constants import RPC
from samp.packets import PacketBuilder, RPCBuilder
from samp.sync import PlayerSyncScheduler

from story_routes import routes
from .scripts import classic_tutorial as tutorial

STAGES = ("", "approach", "kiosk", "return_first", "parking", "enter_first", "start_engine",
          "drive_shop", "medkit_buy", "medkit_use", "exit_shop", "enter_style_car", "drive_style",
          "drive_fuel", "refuel", "leave_fuel", "canister", "enter_shop", "repair_buy",
          "exit_second_shop", "enter_second_car", "drive_arzamas", "drive_mine", "enter_mine",
          "uniform", "deliver_ore", "quit_mine", "exit_mine", "enter_return_car", "return_final", "gift")
COMMANDS = ("tutorial_pause", "tutorial_resume", "tutorial_pickup", "tutorial_interact")
RPC_EVENTS = {RPC.CREATE_PICKUP, RPC.DESTROY_PICKUP, RPC.SCR_DIALOG_BOX, RPC.SCR_SET_INTERIOR}
SCREENS = {2, 3, 10, 13, 28, 31, 33, 39, 63, 65, 73, 76, 87, 114, 127, 128}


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
        self.state, self.tracks = tutorial.setup(self, self)
        self.active = False
        self.last = None
        self.braked = None
        self.handled = set()
        self.kiosk = None
        self.status = "Дядя Слава · жду задание"
        self.legs = dict(routes())
        self.walk.legs = self.legs
        self.foot_return = False
        self.inventory_open = False
        self.inventory_requests = 0
        self.inventory_retry = 0.0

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

    def dialog_answered(self, dialog, row):
        # Keep manual selections ordered with incoming RPCs and task changes.
        self.queue.put(("ManualDialog", (dialog, row)))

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
            self.braked = (time.monotonic(), player.get_position())

    def stopped_for_skip(self):
        player = self.api.session.players.bot
        if (not self.transport.driving_assigned(self.api) or self.api.getbotinterior() != 0
                or self.api.getbottargetposition() is not None):
            return False
        if (not self.braked or player.get_velocity() != (0, 0, 0)
                or math.dist(self.braked[1], player.get_position()) > 0.1):
            self.brake()
            return False
        return time.monotonic() - self.braked[0] >= 1

    def advance(self):
        with self.guard:
            s = self.state
            if (not self.active or s["paused"] or not self.transport.driving_assigned(self.api)
                    or self.api.getbotinterior() != 0 or self.api.getbottargetposition() is not None):
                return
            player = self.api.session.players.bot
            if s["skip_trip_due"] or (s["skip_sent"] and not s["skip_trip_accepted"]):
                return
            if s["route_done"]:
                return
            was_driving = s["route_start"]
            used = self.callbacks["OnPacketSAMPReceive"]({"body": PacketBuilder.vehicle_sync(player)})
            if not used and was_driving:
                self.brake()
            if s["route_done"]:
                self.brake()

    def snapshot(self):
        s = self.state
        key = s["route_stage"]
        if not key or s["route_index"] < 0 or not self.transport.driving_assigned(self.api):
            return None
        route = self.tracks[key]
        i = min(s["route_index"], len(route) - 1)
        return dict(leg="tutorial_" + str(key), index=i + 1, total=len(route),
                    goal=struct.unpack_from("<3f", route[-1][1], 25),
                    target=struct.unpack_from("<3f", route[min(i+1, len(route)-1)][1], 25))

    def progress(self):
        n = self.state["stage"]
        return dict(stage=n, total=len(tutorial.GOALS), stage_id=STAGES[n],
                    next_task=tutorial.GOALS[n] if n < len(tutorial.GOALS) else None,
                    completed=self.state["final_reward_seen"], allowed=bool(n),
                    blocked=None, unmapped=None if n else self.state["goal"])

    def has_pending(self, label, data=None):
        replies = [self.state["reply"], *(item for _, item in self.state["pending"])]
        return any(item and item[2] == label and (data is None or item[1] == data) for item in replies)

    def _events(self):
        while True:
            try:
                name, args = self.queue.get_nowait()
            except Empty:
                break
            try:
                if name == "ManualDialog":
                    dialog, row = args
                    counter = self.state["counter"]
                    if counter.dialog and counter.dialog["dialog_id"] == dialog.get("dialog_id"):
                        if counter.choice and row == counter.choice["l"]:
                            counter.sent = True
                        else:
                            counter.show(self.state["stage"], None, time.monotonic())
                    continue
                if name == "OnPacketBRReceive":
                    screen = args[0]["screen"]
                    if screen["interface_id"] == 33:
                        data = screen["json"]
                        if data.get("c") == 1 or data.get("t") in (16, 34) or data.get("o") == 0:
                            self.inventory_open = False
                        elif data.get("o") == 1 or data.get("t") == 17:
                            self.inventory_open = True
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
        elif stage in (10, 16, 17, 19, 24):
            before = self.state["repeat_pickup_count"]
            self.command("tutorial_pickup")
            if self.state["repeat_pickup_count"] == before:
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
        if s["skip_sent"] and not s["skip_trip_accepted"]:
            if time.monotonic() - s["skip_sent"] > 15:
                return "Машина · сервер не подтвердил перенос за 15 с"
            return "Машина · жду подтверждения переноса"
        if s["skip_trip_due"]:
            return "Машина · полная остановка перед «Да»"
        if s["skip_trip_accepted"] and not s["route_start"]:
            return "Машина · жду новые координаты после переноса"
        if s["route_skip"]:
            return "Машина · жду подтверждения машины или начала следующего маршрута"
        if s["route_done"]:
            route = s["route_stage"]
            if ((route == 7 and n in (7, 8)) or (route == 15 and n in (15, 16))
                    or (route == 22 and n == 23) or (route == 29 and n == 29)):
                self.transport.exit(self.actions, self.api)
                return self.actions.status
            return "Машина · маршрут завершён, жду задание"
        return f"Машина · {tutorial.GOALS[n-1]} · ×{tutorial.SPEED}"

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
                self.actions.enter(key)
                if n == 4:
                    self.transport.remember(self.api)
            api = self.api
            enabled = frozen is False and not npc and bool(n)
            if self.active and not enabled:
                self.brake()
            self.active = enabled
            if s["final_reward_seen"]:
                return "Финальная награда получена"
            if n in (0, 1):
                return self.status
            if api.getbotsyncstate() == "onfoot" and n == 29:
                self.callbacks["OnPacketSAMPReceive"]({"body": PacketBuilder.player_sync(api.session.players.bot)})
            if n in (8, 18):
                counter = s["counter"]
                if counter.dialog or counter.sent:
                    self.walk.stop(api)
                    if self.has_pending("hint close"):
                        return "24/7 · закрываю подсказку"
                    status = counter.respond(api, time.monotonic())
                    if counter.sent and not s["medkit_sent_at"]:
                        s["medkit_sent_at"] = time.monotonic()
                        self.log(status)
                    if status:
                        return status
            if n in (9, 19) and self.has_pending("hint close"):
                self.walk.stop(api)
                return "24/7 · закрываю подсказку"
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
                if s["medkit_used"]:
                    return "Аптечка · применение отправлено, жду смены задания"
                if not self.inventory_open and time.monotonic() >= self.inventory_retry:
                    if self.inventory_requests >= 3:
                        return "Аптечка · инвентарь не открылся, проверьте «Интерфейсы»"
                    self.inventory_requests += 1
                    self.inventory_retry = time.monotonic() + 5.0
                    api.open_inventory()
                return "Аптечка · жду применения" if self.inventory_open else "Аптечка · жду инвентарь"
            if n == 29 and s["lost_car_fallback"]:
                self._walk_home()
            if n in (7, 17) and api.getbotinterior() != 0:
                self.walk.stop(api)
                return "24/7 · жду задание у кассы"
            # The quest HUD may change before the exterior door transfers us.
            if n in (8, 18) and api.getbotinterior() == 0:
                key = STAGES[n - 1]
            if n in (5, 11, 12) or (n == 10 and api.getbotinterior() == 0):
                self.transport.enter(self.actions, api, key, checkpoint, icons)
                return self.actions.status
            if n == 30:
                return "Подарок · жду подтверждения награды"
            self.walk.tick(api, key, True, hired=s["hired"])
            if self.walk.finish and not self.walk.transferred and not self.walk.awaiting_task:
                if n in (8, 18):
                    if self.walk.clock() - self.walk.arrived_at < 0.3 or self.has_pending("hint close"):
                        return "24/7 · жду у точки взаимодействия"
                    if api.getbotinterior() == 0:
                        if n - 1 not in self.handled:
                            self.handled.add(n - 1)
                            api.pickup_interact(18)
                        return "24/7 · жду входа в магазин"
                    return s["counter"].request(api, n, time.monotonic(), self.log) or self.walk.status
                if n in (20, 28):
                    self.transport.enter(self.actions, api, key, checkpoint, icons)
                    return self.actions.status
                if not (n == 24 and s["hired"]) and self.walk.clock() - self.walk.arrived_at >= 0.3:
                    self._interaction(n)
            return self.walk.status or tutorial.GOALS[n-1]
