"""Дядя Слава. One controller per PyRakBR session, driven by server goals."""
import json
import math
import re
import struct
import time
from pathlib import Path

from .routes import Drive

GOALS = (
    "Подойти к дяде Славе", "Перекусить в уличном киоске",
    "Вернуться к дяде Славе", "Подойти к парковке автомобилей",
    "ласточку", "Заведите двигатель автомобиля",
    "Отправиться в магазин '24/7'", "Купить аптечку",
    "Откройте инвентарь и примените аптечку", "Выйти из магазина",
    "Сесть в автомобиль", "Отправиться в Стайлинг-центр",
    "Ехать на заправку",
    "Заправить автомобиль",
    "Отъехать от заправки", "Купить канистру с бензином",
    "Войти в магазин '24/7'", "Купить ремонтный набор",
    "Выйти из магазина '24/7'", "Сесть в автомобиль",
    "Отправиться в Арзамас", "Отправиться к шахте", "Войти в шахту",
    "Переодеться в рабочую форму", "Сдайте руду на ленту",
    "Уволиться с работы и сдать форму", "Выйти из шахты",
    "Сесть в автомобиль", "Вернуться к дяде Славе",
    "Нажми [Получить], чтобы открыть свой подарок",
)

# ponytail: This captures the shop state from the phone trace; other interiors need their own observed state.
SHOP_STATUS = bytes.fromhex(
    "0200000009000000070000005777000003000000577700000500000057770000"
    "0600000057770000c70000007f36010004000000577700000000000057770000"
    "02000000577700000100000057770000"
)
REPAIR_SHOP_STATUS = bytes.fromhex(
    "02000000150000000a000000577700000b000000577700000d000000018301000700000057770000"
    "030000005777000005000000577700000600000057770000c7000000ffee00000400000057770000"
    "0c0000000183010009000000577700000e0000005777000010000000577700001200000057770000"
    "11000000577700000000000057770000130000005777000002000000577700000100000057770000"
    "08000000577700000f00000057770000"
)


WALK = json.loads(Path(__file__).with_name("walk.json").read_text(encoding="utf-8"))
WALKS = {7: "first_door", 16: "canister", 17: "second_door", 20: "second_return",
         23: "mine_door", 24: "locker", 25: "belt", 26: "foreman", 27: "mine_exit",
         28: "mine_return", 29: "farewell"}
SLAVA = (2749.39, -2441.68, 21.81)
SHOP = (1547.13, 414.24, 1001.04)
EXIT = (1544.05, 416.30, 1001.04)
TARGETS = {1: SLAVA, 2: (2744.19, -2429.08, 21.8), 3: SLAVA,
           4: (2747.95, -2424.09, 21.8), 8: SHOP, 10: EXIT, 18: SHOP, 19: EXIT}
CAR_STAGES = (5, 11, 20, 28)
DRIVES = {7: 7, 12: 12, 13: 13, 14: 13, 15: 15, 16: 15, 20: 20, 21: 20, 22: 20, 28: 28, 29: 28}


def normalize(text):
    return " ".join(re.sub(r"\{[0-9a-fA-F]{6,8}\}", "", str(text or "")).casefold().split())


def goal_key(text):
    return re.sub("[«»'“”\\\"]", "", normalize(text)).replace("ё", "е")


def match_goal(text, previous):
    key = goal_key(text)
    names = [goal_key(x) for x in GOALS]
    candidates = [i for i, g in enumerate(names, 1) if key == g]
    if not candidates:
        candidates = [i for i, g in enumerate(names, 1) if g in key]
        if candidates:
            longest = max(len(names[i-1]) for i in candidates)
            candidates = [i for i in candidates if len(names[i-1]) == longest]
    if previous in candidates:
        return previous
    return next((i for i in candidates if i > previous), candidates[0] if candidates else 0)


def tutorial_scheduler(base, quest, lock):
    class Scheduler(base):
        def send_vehicle_sync(self):
            with lock:
                quest.vehicle_step(self.session)
                super().send_vehicle_sync()

    return Scheduler(rate_vehicle_min=0.03, rate_vehicle_max=0.03)


class Tutorial:
    def __init__(self, log):
        self.log = log
        self.api = None
        self.reset()

    def bind(self, api):
        self.api = api

    def reset(self):
        self.stage = self.previous = 0
        self.status = "waiting_quest"
        self.pending = {}
        self.drive = None
        self.car_id = None
        self.call_finished = False
        self.mine_job = False
        self.styling_inside = False
        self.styling_exited = False
        self.transfer_due = None
        self.skip_requested = False
        self.transferred = False
        self.final_reward_at = None
        self.reward_packages_seen = self.reward_cleanup_done = False
        self.final_exp_notice = False
        self.stop_walk = False
        self.walking = False
        self.reset_actions()

    def reset_actions(self):
        self.path_index = 0
        self.pickup_count = 0
        self.next_pickup = self.next_interact = 0
        self.interactions = 0
        self.purchased = self.boarding = self.inventory_open = False
        self.shop_status_due = time.monotonic() + 1.2

    def manual(self):
        if self.stage and self.status == "running":
            self.status = "manual_stage"
            self.pending.clear()
            self.drive = None
            self.cancel_walk()

    def cancel_walk(self):
        if self.walking and self.api.getbottargetposition() is not None:
            self.api.StopMoveToCoord(reason="tutorial_goal")
        self.walking = False
        self.stop_walk = False

    def goal(self, text):
        if self.final_reward_at is not None or not text.strip():
            return
        stage = match_goal(text, self.previous)
        if stage == self.stage and (stage or self.status == "unknown"):
            return
        self.stage = stage
        self.status = "running" if stage else "unknown"
        self.log(f"Этап {stage}/30 · {text[:160]}" if stage else f"Неизвестная цель · {text[:160]}")
        self.pending = {k: v for k, v in self.pending.items() if k in ("hint close", "quest reward")}
        self.stop_walk = self.walking
        self.reset_actions()
        if not stage:
            self.drive = None
            return
        self.previous = stage
        if stage in (20, 28):
            self.transferred = self.skip_requested = False
        key = DRIVES.get(stage)
        if self.transferred and stage in (22, 23, 29):
            key = 22 if stage != 29 else 29
        if self.drive and self.drive.key != key:
            self.drive = None
        if key and not self.drive:
            self.drive = Drive(key)
        if stage == 6:
            self.schedule(13, {"c": 13, "t": 0, "s": 3, "b": 2}, 1.7, "engine button")
        if stage == 10:
            self.schedule(33, {"t": 16}, 0.3, "inventory close")
        if stage == 30:
            self.schedule(None, struct.pack("<IB", 14, 2), 0.9, "open reward")

    def progress(self):
        if self.drive and not self.drive.done:
            return self.drive.progress()
        return None

    def vehicle_step(self, session):
        if self.status != "running" or not self.drive or self.drive.done or self.styling_inside:
            return
        player = session.players.bot
        if self.car_id and player.get_current_vehicle_id() != self.car_id:
            return
        now = time.monotonic()
        after_transfer = (self.drive.key in (22, 29) and self.transfer_due is not None
                          and now >= self.transfer_due)
        after_styling = self.drive.key == 13 and self.styling_exited
        if self.drive.advance(player, now, self.call_finished, after_transfer or after_styling):
            self.car_id = self.drive.vehicle
            car = session.stream.get_vehicle(self.car_id)
            if car:
                car.update_position(*player.get_position())
            if self.drive.done:
                player.lr = player.ud = player.keys = 0
                player.reset_velocity()
                self.log("Прибытие · " + self.drive.progress()["name"])

    def schedule(self, gui, data, delay, label):
        self.pending.setdefault(label, (time.monotonic() + delay, gui, data))

    def interact(self, payload):
        from samp.constants import RPC
        from samp.packets import PacketBuilder, RPCBuilder
        packet = PacketBuilder.rpc(RPCBuilder.create(RPC.PICKED_UP_INTERACT, payload))
        self.api.session._sender.send(packet, rpc_name="picked_up_interact")

    def send(self, gui, data):
        if gui is None:
            self.interact(data)
        elif not self.api.session.send_json(gui, data, packet_name="interface_tutorial"):
            raise RuntimeError("UI send failed")

    def flush(self, now):
        for label, (due, gui, data) in list(self.pending.items()):
            if now < due:
                continue
            purchase = label in ("medkit purchase", "repair purchase")
            if purchase and self.pickup_count < 5:
                continue
            del self.pending[label]
            self.send(gui, data)
            self.log(f"Этап {self.stage} · {label}")
            if purchase:
                self.purchased = True
            elif label == "uncle call line" and self.stage == 7:
                self.call_finished = True
            elif label == "mine job accept":
                self.mine_job = True
                self.reset_actions()
            elif label == "reward packages":
                self.schedule(127, {"cmd": 4, "id": 4, "pg": 1}, 0.5, "reward package open")
            elif label == "level up notice" and self.final_exp_notice:
                self.schedule(13, {"c": 13, "t": 1, "s": -1, "b": 2}, 0.5, "final exp notice")
            elif label == "skip trip":
                self.skip_requested = True

    def rpc(self, rpc_id, payload):
        if rpc_id == 434 and self.stage == 12 and payload in (b"\x00", b"\x01"):
            if self.styling_inside and payload == b"\x00":
                self.styling_exited = True
            self.styling_inside = payload == b"\x01"

    def dialog(self, title, info):
        if self.status != "running":
            return
        if self.stage == 4 and "Вызов транспорта" in title:
            self.schedule(10, {"r": 1, "i": "1.", "l": 0}, 0.8, "tutorial car")
        if self.stage in (8, 18) and not self.purchased and "Магазин 24/7" in title:
            medkit = self.stage == 8
            item = "2. Аптечка" if medkit else "6. Ремонтный набор"
            if item in info:
                if medkit:
                    self.schedule(13, {"c": 13, "t": 1, "s": -1, "b": 1}, 0.36, "shop notice")
                self.schedule(10, {"r": 1, "i": item, "l": 1 if medkit else 5}, 1.42,
                              "medkit purchase" if medkit else "repair purchase")
        dialogs = {16: ("Покупка канистры", 0.9, "canister purchase"),
                   24: ("Работа шахтера", 0.8, "mine job accept"),
                   25: ("Рабочий день - Завершен", 1.2, "mine day complete"),
                   29: ("Награда", 1.2, "tutorial reward"),
                   30: ("Награда", 1.4, "tutorial reward")}
        if self.stage in dialogs:
            expected, delay, label = dialogs[self.stage]
            if expected in title:
                self.schedule(10, {"r": 1, "i": "", "l": -1}, delay, label)

    def ui(self, gui_id, data):
        if self.status in ("failed", "completed") or not isinstance(data, dict):
            return
        if gui_id == 39 and data.get("o") == 1 and data.get("mq"):
            self.goal(str(data["mq"]).strip())
            return
        if self.status == "manual_stage" or (not self.stage and gui_id != 76):
            return
        if gui_id == 31 and data.get("o") == 1 and data.get("h") == "Задание выполнено":
            self.schedule(31, {"c": 1}, 0.8, "quest reward")
            return
        if gui_id == 28 and self.stage == 12 and data.get("c") == 1:
            self.schedule(28, {"t": 0}, 0.1, "styling close")
            return
        if gui_id == 13 and self.stage in (22, 29) and data.get("not") == 1 and self.skip_requested:
            self.transferred = True
            self.transfer_due = time.monotonic() + 2.5
            self.skip_requested = False
            self.drive = Drive(self.stage)
            self.log("Пропуск поездки подтверждён, ожидаю перемещения")
            return
        if data.get("o") != 1 and not (gui_id == 63 and data.get("t") == 1 or gui_id == 73 and self.stage == 30):
            return
        if (gui_id == 13 and self.stage in (22, 29) and data.get("s") == 71
                and data.get("t") == 5 and data.get("k") == "Да"):
            self.schedule(13, {"c": 13, "t": 0, "s": 71, "b": 0}, 1.1, "skip trip")
            return
        if gui_id == 13 and self.stage == 30 and data.get("s") == 91:
            self.schedule(13, {"c": 13, "t": 1, "s": 91, "b": data.get("b", 1)}, 7.1, "level up notice")
            return
        if gui_id == 13 and self.stage == 30 and data.get("b") == 2 and "опыта" in str(data.get("i", "")):
            self.final_exp_notice = True
            return
        if (gui_id == 13 and self.stage == 30 and self.final_reward_at is None
                and "20000" in str(data.get("i", ""))):
            self.final_reward_at = time.monotonic()
            self.log("Сервер прислал уведомление о награде 20 000")
        if gui_id == 13 and self.stage >= 7 and data.get("b") in (0, 1, 2):
            ack = {"c": 13, "t": 1, "s": -1, "b": 0 if self.stage in (8, 18) else data["b"]}
            if self.stage == 19 and data.get("i") == "Цель изменена":
                self.schedule(13, {"c": 13, "t": 1, "s": -1, "b": 0}, 1.5, "shop exit notice")
                self.log("[TUTORIAL] shop exit notice b=0 queued")
            elif self.stage in (8, 18) and data.get("i") == "Цель изменена":
                self.schedule(13, ack, 1.0 if self.stage == 8 else 3.0, "shop notice b=0")
            else:
                self.send(13, ack)
                self.log(f"[TUTORIAL] notification confirmed b={ack['b']} stage={self.stage}")
            return
        if gui_id == 76:
            if self.stage >= 29:
                self.schedule(76, {"t": 1}, 2.2, "final cinematic")
            else:
                self.send(76, {"t": 1})
                self.log("[TUTORIAL] cinematic skipped")
            return
        elif gui_id == 63 and self.stage in (1, 3, 23, 26, 29):
            buttons = data.get("b", [])
            if (isinstance(buttons, list) and buttons and isinstance(buttons[0], dict) and type(buttons[0].get("bk", 0)) is int
                    and (len(buttons) == 1 or (self.stage == 26 and len(buttons) == 2
                                              and isinstance(buttons[1], dict) and buttons[0].get("bk") == 0 and buttons[1].get("bk") == 1))):
                self.schedule(63, {"bk": int(buttons[0].get("bk", 0))},
                         2.0 if self.stage == 26 else 1.7 if self.stage == 29 else
                         1.2 if self.stage == 23 else 3.0,
                         "NPC reply")
                return
        elif (gui_id == 127 and self.stage == 30 and data.get("o") == 1
              and not self.reward_packages_seen):
            items = data.get("cdata", [])
            if isinstance(items, list) and {1, 2, 3, 4}.issubset(
                    item.get("id") for item in items if isinstance(item, dict)):
                self.reward_packages_seen = True
                self.schedule(127, {"cmd": 8, "pg": 1, "vn": [4, 2, 3, 1]}, 0.8, "reward packages")
                return
        elif (gui_id == 127 and data.get("o") == 1 and self.final_reward_at
              and not self.reward_cleanup_done
              and time.monotonic() - self.final_reward_at < 30):
            self.reward_cleanup_done = True
            self.schedule(127, {"c": 1}, 1.4, "reward close")
            self.log("[TUTORIAL] закрытие финального экрана Добычи поставлено в очередь")
            return
        elif gui_id == 128 and self.stage == 30 and data.get("o") == 1:
            self.schedule(128, {"c": 2}, 3.1, "reward viewed")
            return
        elif gui_id == 73 and self.stage == 30:
            if data.get("bcc") == 0 and "cc" in data:
                self.schedule(73, {"cs": 2, "t": 2, "type": 1}, 4.9, "case start")
                return
            if data.get("t") == 2 and isinstance(data.get("pr"), list):
                self.schedule(73, {"bt1": data["pr"], "t": 3}, 5.5, "case reveal")
                return
            if data.get("bcc") == 1:
                self.schedule(73, {"d": 1, "t": 4}, 1.4, "case close")
                return
        elif gui_id == 31 and self.stage == 24:
            if data.get("g") == 1 and data.get("p_max") in (50, 100):
                self.schedule(31, {"t": 1}, 9.1, "mine dig")
                return
            if data.get("g") == 2:
                self.schedule(31, {"s": 1}, 0.8, "mine dig confirm")
                return
        elif gui_id == 87 and data.get("id") in (23, 21, 22, 24, 2, 3):
            self.log(f"[TUTORIAL] hint id={data['id']} received at stage={self.stage}")
            self.schedule(87, {"c": 1}, 1.8 if data["id"] == 22 else 0.15 if data["id"] == 24
                     else 1.3 if data["id"] == 3 else 0.8, "hint close")
            return
        elif gui_id == 3 and self.stage == 2 and data.get("m") == 100000:
            self.schedule(3, {"r": 8, "t": 1}, 1.0, "kiosk meal")
            return
        elif gui_id == 10 and self.stage == 4 and "Вызов транспорта" in str(data.get("c", "")):
            self.schedule(10, {"r": 1, "i": "1.", "l": 0}, 0.8, "tutorial car")
            return
        elif gui_id == 65 and self.stage >= 7 and data.get("t") == 2:
            self.schedule(65, {"b": 1, "t": 2}, 1.2, "uncle call answer")
            return
        elif gui_id == 114 and self.stage >= 7:
            duration = data.get("d", 1)
            self.log(f"[TUTORIAL] uncle line stage={self.stage} duration={duration}")
            self.schedule(114, {"c": 1}, min(30.0, max(0.5, float(duration))) if isinstance(duration, (int, float)) else 1.0, "uncle call line")
            return
        elif gui_id == 28 and self.stage == 12:
            self.schedule(28, {"t": 1, "d": "FF840410", "m": -1}, 4.8, "tutorial styling")
            return
        elif gui_id == 2 and self.stage == 14 and type(data.get("m")) is int:
            self.schedule(2, {"f": 1, "t": 0, "v": int(data.get("m", 0))}, 1.1, "tutorial refuel")
            return
        elif (gui_id == 33 and self.stage == 9 and data.get("o") == 1
              and isinstance(data.get("it"), list) and 22 in data["it"]):
            items = data["it"]
            slots = [items[i+2] for i in range(0, len(items)-4, 5)
                     if items[i] == 22 and type(items[i+2]) is int and 0 <= items[i+2] < 256]
            if len(items) % 5 == 0 and not slots:
                return
            slot = slots[0] if slots else 1
            self.inventory_open = True
            self.schedule(33, {"ga": 22, "os": slot, "s": slot, "t": 19}, 3.0, "medkit use")
            return
        return

    def tick(self, frozen, checkpoint, icons):
        if self.status in ("failed", "manual_stage", "completed") or not self.api.is_connected():
            return
        try:
            now = time.monotonic()
            if self.stop_walk:
                self.cancel_walk()
            self.flush(now)
            if self.final_reward_at is not None:
                if not self.pending and now - self.final_reward_at >= 10:
                    self.status = "completed"
                return
            if self.stage == 9 and not self.inventory_open and "hint close" not in self.pending:
                self.inventory_open = "medkit use" in self.pending or bool(self.api.open_inventory())
            if self.stage in (8, 18) and now >= self.shop_status_due and self.api.getbotinterior() == 1:
                self.interact(SHOP_STATUS if self.stage == 8 else REPAIR_SHOP_STATUS)
                self.shop_status_due = now + 1.01
            if not self.stage or frozen or self.styling_inside or self.api.getbottargetposition() is not None:
                return
            self.walking = False
            if any(k in self.pending for k in ("NPC reply", "hint close", "inventory close",
                                              "tutorial car", "kiosk meal", "mine job accept")):
                return
            self.navigate(now, checkpoint, icons)
        except (ValueError, RuntimeError, OSError, TypeError, KeyError, AttributeError) as exc:
            self.status = "failed"
            self.log(f"Ошибка на этапе {self.stage} · {type(exc).__name__}")

    def navigate(self, now, checkpoint, icons):
        api = self.api
        pos = api.getbotposition()
        if not pos or len(pos) != 3 or not all(map(math.isfinite, pos)):
            return
        stage = self.stage
        sync = api.getbotsyncstate()
        if sync == "vehicle":
            # Stay in the car until the last recorded frame at a parking spot.
            parking = {7: 7, 16: 15, 23: 22, 29: 29}
            if stage in parking and self.drive and self.drive.key == parking[stage] and self.drive.done:
                api.setbotvehicle(0)
            return
        if sync != "onfoot" or stage in (6, 9, 12, 13, 14, 15, 21, 22, 30):
            return
        inside = stage in (8, 10, 18, 19, 24, 25, 26, 27)
        if inside != bool(api.getbotinterior()):
            return
        if stage in CAR_STAGES and self.boarding:
            return

        path = "ore" if stage == 24 and self.mine_job else WALKS.get(stage)
        if path:
            points = WALK[path]
            if self.path_index == 0:
                nearest = min(range(len(points)), key=lambda i: math.dist(pos, points[i]))
                if math.dist(pos, points[nearest]) <= 3:
                    self.path_index = nearest
            while self.path_index < len(points) and math.dist(pos, points[self.path_index]) <= 0.85:
                self.path_index += 1
            if self.path_index < len(points):
                self.walk(pos, points[self.path_index])
                return
            target = points[-1]
        elif stage in CAR_STAGES:
            target = None
        else:
            target = TARGETS.get(stage)
        if stage in CAR_STAGES:
            self.board(pos)
            return
        if target is None:
            return
        if stage in (1, 3, 29):
            nearby = [v["position"] for v in icons.values() if v.get("type") == 85
                      and v.get("style") == 0 and math.dist(v["position"], SLAVA) < 6]
            if len(nearby) == 1:
                target = nearby[0]
            elif checkpoint and math.dist(checkpoint[:3], SLAVA) < 6:
                target = checkpoint[:3]
        if math.dist(pos, target) > 1.0:
            self.walk(pos, target)
            return
        if path == "ore" or self.purchased:
            return
        if stage in (1, 2, 3, 4, 23, 26, 29) and now >= self.next_interact and self.interactions < 3:
            if stage not in (2, 4) or self.pickup_count:
                api.pickup_interact(18)
                self.next_interact = now + 4
                self.interactions += 1
                return
        if stage in (1, 3, 29):
            return
        limit = 30 if stage in (8, 10, 16, 17, 18, 19) else 6 if stage == 24 else 3
        if self.pickup_count >= limit or now < self.next_pickup:
            return
        choices = []
        for pid, row in api.getallpickups().items():
            point = (row["x"], row["y"], row["z"])
            if math.dist(point, target) <= 3 and math.dist(point, pos) <= 3:
                choices.append((math.dist(point, target), pid))
        if choices:
            api.SendPickup(min(choices)[1])
            self.pickup_count += 1
            self.next_pickup = now + (0.3 if limit > 3 else 3)
        elif stage in (2, 4) and now >= self.next_interact and self.interactions < 3:
            api.pickup_interact(18)
            self.next_interact = now + 4
            self.interactions += 1

    def walk(self, pos, point):
        if math.dist(pos, point) <= 55 and abs(pos[2] - point[2]) <= 5:
            self.api.MoveToCoord(*point, mode="walk", completion_distance=0.45, stop_on_dialog=True)
            self.walking = True

    def board(self, pos):
        cars = []
        for vid, row in self.api.getallvehicles().items():
            if self.car_id is not None and vid != self.car_id:
                continue
            point = (row["x"], row["y"], row["z"])
            if 0 < vid < 65535 and math.dist(pos, point) < 40 and abs(pos[2] - point[2]) <= 4:
                cars.append((vid, point))
        if len(cars) != 1:
            return
        vid, point = cars[0]
        if math.dist(pos, point) > 2.5:
            self.walk(pos, point)
        elif self.api.setbotvehicle(vid, seat_id=0):
            self.car_id = vid
            self.boarding = True
            self.log(f"Посадка в автомобиль {vid}")
