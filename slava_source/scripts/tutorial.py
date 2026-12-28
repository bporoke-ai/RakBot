"""Small, opt-in tutorial driver for the RakSAMP relay."""

import os
import re
from bisect import bisect_right
import math
import struct
import time
from pathlib import Path

from br_side.constants import RPC as BrRpc, PacketReliability as BrRel
from br_side.parsers import parse_interface_sync, parse_show_dialog
from samp_side.constants import PacketID as SampID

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


def load_car_route(filename="tutorial_car_route.bin"):
    raw = Path(__file__).with_name(filename).read_bytes()
    if raw[:4] != b"BRTR" or len(raw) < 6:
        raise ValueError("tutorial car route header")
    count = struct.unpack_from("<H", raw, 4)[0]
    if len(raw) != 6 + count * 70 or count < 2:
        raise ValueError("tutorial car route length")
    route = tuple((struct.unpack_from("<f", raw, 6 + i * 70)[0], raw[10 + i * 70:76 + i * 70])
                  for i in range(count))
    if any(packet[:1] != b"\x22" or len(packet) != 66 for _, packet in route):
        raise ValueError("tutorial car route packet")
    return route


def setup(api, events):
    if os.environ.get("BRBYPASS_TUTORIAL") != "1":
        return

    routes = {7: load_car_route(), 12: load_car_route("tutorial_styling_route.bin"),
              13: load_car_route("tutorial_fuel_route.bin"),
              15: load_car_route("tutorial_fuel_exit_route.bin"),
              20: load_car_route("tutorial_arzamas_route.bin"),
              22: load_car_route("tutorial_mine_approach_route.bin"),
              28: load_car_route("tutorial_return_route.bin"),
              29: load_car_route("tutorial_uncle_approach_route.bin")}
    route_times = {stage: [t for t, _ in route] for stage, route in routes.items()}
    state = {"goal": "", "stage": 0, "paused": False, "due": 0.0, "reply": None,
             "pickups": {}, "route_start": 0.0, "route_index": -1,
             "stage7_call_sent": False,
             "route_vehicle": 0, "route_skip": False, "route_done": False,
             "styling_exited": False,
             "fuel_route_complete": False,
             "route_log": 0.0, "paused_at": 0.0, "repeat_pickup": False,
             "repeat_pickup_last": 0.0, "repeat_pickup_count": 0,
             "onfoot_pos": None, "near_pickup_since": 0.0,
             "shop_notice_due": 0.0, "shop_status_due": 0.0,
             "shop_status_count": 0, "medkit_sent_at": 0.0,
             "repair_reply": None, "repair_due": 0.0, "repair_log_at": 0.0,
             "repair_menu": "не получено",
             "medkit_hint_seen": False, "medkit_wait_reported": False,
             "skip_trip_due": 0.0, "skip_trip_accepted": False,
             "skip_warp_due": 0.0, "lost_car_since": 0.0, "lost_car_fallback": False,
             "reward_open_due": 0.0,
             "final_reward_seen": False, "final_reward_at": 0.0,
             "reward_cleanup_due": 0.0, "reward_cleanup_done": False,
             "reward_packages_seen": False,
             "final_exp_notice": False,
             "quest_reward_due": 0.0}

    def schedule(gui, data, delay, label):
        state["due"] = time.monotonic() + delay
        state["reply"] = (gui, data, label, state["stage"])
        api.log(f"[TUTORIAL] {label} queued stage={state['stage']}")

    def on_command(cmd, text):
        if cmd == "tutorial_pause":
            state["paused"] = True
            state["paused_at"] = time.monotonic()
            api.log("[TUTORIAL] paused")
            return True
        if cmd == "tutorial_resume":
            state["paused"] = False
            if state["route_start"] and state["paused_at"]:
                state["route_start"] += time.monotonic() - state["paused_at"]
            state["paused_at"] = 0.0
            api.log("[TUTORIAL] resumed")
            return True
        if cmd == "tutorial_pickup" and state["stage"] in (2, 4, 16, 17, 24) and not state["paused"]:
            target = {2: (2744.19, -2429.08), 4: (2747.95, -2424.09),
                      16: (2241.57, -1783.60), 17: (2241.66, -1796.44),
                      24: (540.51, 515.35)}[state["stage"]]
            near = [(math.dist(pos[:2], target), pickup_id) for pickup_id, pos in state["pickups"].items()]
            if not near or min(near)[0] > 5:
                api.log(f"[TUTORIAL] no pickup near stage={state['stage']}")
                return True
            _, pickup_id = min(near)
            api.send_br_rpc(BrRpc.PICKED_UP_PICKUP, struct.pack("<I", pickup_id))
            api.log(f"[TUTORIAL] pickup {pickup_id} sent stage={state['stage']}")
            if state["stage"] in (16, 17, 24):
                state["repeat_pickup"] = True
                state["repeat_pickup_last"] = time.monotonic()
                state["repeat_pickup_count"] = 1
            return True
        if cmd == "tutorial_pickup" and state["stage"] in (10, 18, 19) and not state["paused"]:
            state["repeat_pickup"] = True
            send_repeat_pickup()
            return True
        if cmd == "tutorial_interact" and state["stage"] in (1, 2, 3, 4, 29) and not state["paused"]:
            api.send_br_rpc(BrRpc.PICKED_UP_INTERACT, struct.pack("<I", 18))
            api.log(f"[TUTORIAL] interact 18 sent stage={state['stage']}")
            return True
        return False

    def tick_repair():
        now = time.monotonic()
        if state["repair_reply"] and now >= state["repair_due"]:
            data = state["repair_reply"]
            state["repair_reply"] = None
            if api.send_br_interface(10, data, reliability=BrRel.RELIABLE, ordering_channel=0) is False:
                api.log("[REPAIR] stage=18 · клиент отклонил отправку выбора")
                state["repair_menu"] = "отправка отклонена"
                state["repeat_pickup"] = True
                return
            state["medkit_sent_at"] = now
            state["repair_log_at"] = now + 10
            api.log("[TUTORIAL] repair purchase sent stage=18")
        elif state["repair_log_at"] and now >= state["repair_log_at"]:
            state["repair_log_at"] = 0.0
            if state["medkit_sent_at"]:
                api.log("[REPAIR] stage=18 · выбор отправлен, сервер ещё не выдал этап 19")
            else:
                api.log(f"[REPAIR] stage=18 · меню: {state['repair_menu']} · pickup={state['repeat_pickup_count']}")

    def read_repair_dialog(dialog):
        if not dialog or dialog.get("dialog_id") in (None, -1, 65535):
            state["repair_reply"] = None
            state["repeat_pickup"] = True
            return
        title = re.sub(r"\{[0-9a-f]{6}\}", "", dialog["dialog_title"], flags=re.I)
        style = dialog["dialog_style"]
        if "магазин 24/7" not in title.casefold() or style not in (2, 4, 5):
            state["repair_reply"] = None
            state["repair_menu"] = "получен другой диалог"
            return
        rows = dialog["dialog_info"].splitlines()[int(style == 5):]
        matches = []
        for slot, row in enumerate(rows):
            text = re.sub(r"\{[0-9a-f]{6}\}", "", row.split("\t", 1)[0], flags=re.I).strip()
            name = re.sub(r"^\d+[.)]\s*", "", text)
            if name.casefold() == "ремонтный набор":
                matches.append({"r": 1, "i": text, "l": slot})
        if len(matches) != 1:
            state["repair_reply"] = None
            state["repair_menu"] = f"список получен, совпадений по товару: {len(matches)}"
            api.log(f"[REPAIR] stage=18 · {state['repair_menu']}")
            return
        if state["repair_reply"] != matches[0]:
            state["repair_reply"] = matches[0]
            state["repair_due"] = time.monotonic() + 1.42
            api.log(f"[REPAIR] stage=18 · ремкомплект найден, строка {matches[0]['l'] + 1}")
        state["repair_menu"] = "ремкомплект найден"
        state["repeat_pickup"] = False

    def on_packet(event):
        if state["stage"] == 18 and not state["paused"]:
            tick_repair()
        send_repeat_pickup()
        if state["reward_cleanup_due"] and time.monotonic() >= state["reward_cleanup_due"]:
            state["reward_cleanup_due"] = 0.0
            api.send_br_interface(127, {"c": 1}, reliability=BrRel.RELIABLE, ordering_channel=0)
            api.log("[TUTORIAL] финальный экран Добычи закрыт")
        if state["quest_reward_due"] and not state["paused"] and time.monotonic() >= state["quest_reward_due"]:
            state["quest_reward_due"] = 0.0
            api.send_br_interface(31, {"c": 1}, reliability=BrRel.RELIABLE, ordering_channel=0)
            api.log("[QUEST] окно награды закрыто")
        if (state["stage"] in (8, 18) and state["shop_status_due"] and not state["paused"]
                and time.monotonic() >= state["shop_status_due"]):
            api.send_br_rpc(BrRpc.PICKED_UP_INTERACT,
                            SHOP_STATUS if state["stage"] == 8 else REPAIR_SHOP_STATUS)
            state["shop_status_count"] += 1
            if state["shop_status_count"] == 1:
                api.log("[TUTORIAL] shop RPC 413 state stream started")
            state["shop_status_due"] = time.monotonic() + 1.01
        if state["shop_notice_due"] and not state["paused"] and time.monotonic() >= state["shop_notice_due"]:
            state["shop_notice_due"] = 0.0
            notice_bit = 0 if state["stage"] == 19 else 1
            api.send_br_interface(13, {"c": 13, "t": 1, "s": -1, "b": notice_bit},
                                  reliability=BrRel.RELIABLE, ordering_channel=0)
            api.log(f"[TUTORIAL] shop notice b={notice_bit} sent")
        if state["skip_trip_due"] and not state["paused"] and time.monotonic() >= state["skip_trip_due"]:
            state["skip_trip_due"] = 0.0
            api.send_br_interface(13, {"c": 13, "t": 0, "s": 71, "b": 0},
                                  reliability=BrRel.RELIABLE, ordering_channel=0)
            api.log("[TUTORIAL] skip trip yes sent")
        if state["reward_open_due"] and not state["paused"] and time.monotonic() >= state["reward_open_due"]:
            state["reward_open_due"] = 0.0
            api.send_br_rpc(BrRpc.PICKED_UP_INTERACT, struct.pack("<IB", 14, 2))
            api.log("[TUTORIAL] reward screen requested")
        if state["reply"] and not state["paused"] and time.monotonic() >= state["due"]:
            gui, data, label, stage = state["reply"]
            if label == "medkit purchase" and state["repeat_pickup_count"] < 5:
                state["due"] = time.monotonic() + 0.3
            else:
                state["reply"] = None
            if state["reply"] is None and (stage == state["stage"] or label == "hint close"):
                api.send_br_interface(gui, data,
                                      reliability=BrRel.RELIABLE, ordering_channel=0)
                api.log(f"[TUTORIAL] {label} sent stage={stage}")
                if label == "uncle call line" and stage == 7:
                    state["stage7_call_sent"] = True
                if label == "level up notice" and state["final_exp_notice"]:
                    state["final_exp_notice"] = False
                    schedule(13, {"c": 13, "t": 1, "s": -1, "b": 2}, 0.5, "final exp notice")
                if label == "medkit purchase":
                    state["medkit_sent_at"] = time.monotonic()
                if label == "mine job accept":
                    state["repeat_pickup"] = False
                    api.log("[TUTORIAL] mine job accepted; walk to ore")
                if label == "reward packages":
                    schedule(127, {"cmd": 4, "id": 4, "pg": 1}, 0.5, "reward package open")
        if (state["stage"] in (8, 18) and state["medkit_sent_at"] and not state["medkit_wait_reported"]
                and time.monotonic() - state["medkit_sent_at"] > 5.0):
            state["medkit_wait_reported"] = True
            if not state["medkit_hint_seen"]:
                api.log(f"[TUTORIAL] shop response missing: server did not send UI 87 id={22 if state['stage'] == 8 else 24}")
        body = event.get("body", b"")
        if body[:1] != b"\x1b":
            return False
        screen = parse_interface_sync(body[1:])
        if not screen or "interface_id" not in screen:
            return False
        gui_id = screen["interface_id"]
        data = screen["json"]
        if gui_id == 31 and data.get("o") == 1 and data.get("h") == "Задание выполнено":
            api.log(f"[QUEST] награда: {data.get('m', '')}")
            state["quest_reward_due"] = time.monotonic() + 0.8
        if gui_id == 127 and isinstance(data.get("rub"), int) and data["rub"] >= 0:
            api.log(f"[QUEST] наличные: {data['rub']} ₽")
        if state["stage"] in (8, 18) and gui_id in (39, 87):
            api.log(f"[TUTORIAL] incoming UI {gui_id} at medkit: {data}")
        if gui_id == 39 and data.get("o") == 1:
            goal = str(data.get("mq", "")).strip()
            if goal and goal != state["goal"]:
                if state["final_reward_seen"]:
                    state["goal"] = goal
                    state["stage"] = 0
                    api.log(f"[QUEST] цель: {goal}")
                    return False
                matches = [i for i, name in enumerate(GOALS, 1) if name == goal]
                if not matches:
                    matches = [i for i, name in enumerate(GOALS, 1) if name in goal]
                previous_stage = state["stage"]
                state["stage"] = next((i for i in matches if i > state["stage"]), matches[0] if matches else 0)
                state["goal"] = goal
                if previous_stage == 18 and state["stage"] == 19:
                    api.log("[REPAIR] сервер выдал этап 19")
                state["repair_reply"] = None
                state["repair_menu"] = "не получено"
                state["repair_log_at"] = time.monotonic() + 10 if state["stage"] == 18 else 0.0
                if not (state["reply"] and state["reply"][2] == "hint close"):
                    state["reply"] = None
                state["repeat_pickup"] = state["stage"] == 8
                state["repeat_pickup_last"] = 0.0
                state["repeat_pickup_count"] = 0
                state["onfoot_pos"] = None
                state["near_pickup_since"] = 0.0
                state["shop_notice_due"] = 0.0
                state["shop_status_due"] = time.monotonic() + 1.2 if state["stage"] in (8, 18) else 0.0
                state["shop_status_count"] = 0
                state["medkit_sent_at"] = 0.0
                state["medkit_hint_seen"] = False
                state["medkit_wait_reported"] = False
                api.log(f"[TUTORIAL] goal {state['stage']}: {goal}")
                if state["stage"] in routes and state["stage"] not in (22, 29):
                    state["route_start"] = 0.0
                    state["route_index"] = -1
                    state["route_vehicle"] = 0
                    state["route_skip"] = False
                    state["route_done"] = False
                if state["stage"] == 7:
                    state["stage7_call_sent"] = False
                if state["stage"] == 28:
                    state["skip_trip_accepted"] = False
                    state["skip_warp_due"] = 0.0
                if state["stage"] == 29:
                    state["lost_car_since"] = 0.0
                    state["lost_car_fallback"] = False
                if state["stage"] == 6:
                    schedule(13, {"c": 13, "t": 0, "s": 3, "b": 2}, 1.7, "engine button")
                if state["stage"] == 10:
                    schedule(33, {"t": 16}, 0.3, "inventory close")
                if state["stage"] == 30:
                    state["reward_open_due"] = time.monotonic() + 0.9
        if gui_id == 28 and state["stage"] == 12 and data.get("c") == 1:
            schedule(28, {"t": 0}, 0.1, "styling close")
        if state["paused"] or (data.get("o") != 1 and not (gui_id == 63 and data.get("t") == 1)
                              and not (gui_id == 73 and state["stage"] == 30)):
            if gui_id == 13 and data.get("not") == 1 and state["stage"] in (22, 29):
                state["skip_trip_accepted"] = True
                state["route_start"] = 0.0
                state["route_index"] = -1
                state["route_done"] = False
                state["route_skip"] = False
                state["skip_warp_due"] = time.monotonic() + 2.5
                state["lost_car_since"] = 0.0
                api.log("[TUTORIAL] skip trip accepted; waiting for server vehicle transfer")
            return False
        if (gui_id == 13 and state["stage"] in (22, 29) and data.get("s") == 71
                and data.get("t") == 5 and data.get("k") == "Да"):
            state["skip_trip_due"] = time.monotonic() + 1.1
            api.log("[TUTORIAL] skip trip prompt received; yes queued")
            return False
        if gui_id == 13 and state["stage"] == 30 and data.get("s") == 91:
            schedule(13, {"c": 13, "t": 1, "s": 91, "b": data.get("b", 1)}, 7.1, "level up notice")
            return False
        if gui_id == 13 and state["stage"] == 30 and data.get("b") == 2 and "опыта" in str(data.get("i", "")):
            state["final_exp_notice"] = True
            return False
        if (gui_id == 13 and state["stage"] == 30 and not state["final_reward_seen"]
                and re.search(r"(?<!\d)20[ .\u00a0\u202f]?000(?!\d)", str(data.get("i", "")))):
            state["final_reward_seen"] = True
            state["final_reward_at"] = time.monotonic()
            api.log("[TUTORIAL] обучение завершено: финальная награда получена")
        if gui_id == 13 and state["stage"] >= 7 and data.get("b") in (0, 1, 2):
            ack = {"c": 13, "t": 1, "s": -1, "b": 0 if state["stage"] in (8, 18) else data["b"]}
            if state["stage"] == 19 and data.get("i") == "Цель изменена":
                state["shop_notice_due"] = time.monotonic() + 1.5
                api.log("[TUTORIAL] shop exit notice b=0 queued")
            elif state["stage"] in (8, 18) and data.get("i") == "Цель изменена":
                schedule(13, ack, 1.0 if state["stage"] == 8 else 3.0, "shop notice b=0")
            else:
                api.send_br_interface(13, ack,
                                      reliability=BrRel.RELIABLE, ordering_channel=0)
                api.log(f"[TUTORIAL] notification confirmed b={ack['b']} stage={state['stage']}")
            return False
        if gui_id == 76:
            if state["stage"] >= 29:
                schedule(76, {"t": 1}, 2.2, "final cinematic")
            else:
                api.send_br_interface(76, {"t": 1})
                api.log("[TUTORIAL] cinematic skipped")
            return True
        elif gui_id == 63 and state["stage"] in (1, 3, 23, 26, 29):
            buttons = data.get("b", [])
            if (isinstance(buttons, list) and buttons and isinstance(buttons[0], dict)
                    and (len(buttons) == 1 or (state["stage"] == 26 and len(buttons) == 2
                                              and buttons[0].get("bk") == 0 and buttons[1].get("bk") == 1))):
                schedule(63, {"bk": int(buttons[0].get("bk", 0))},
                         2.0 if state["stage"] == 26 else 1.7 if state["stage"] == 29 else
                         1.2 if state["stage"] == 23 else 3.0,
                         "NPC reply")
                return True
        elif (gui_id == 127 and state["stage"] == 30 and data.get("o") == 1
              and not state["reward_packages_seen"]):
            items = data.get("cdata", [])
            if isinstance(items, list) and {1, 2, 3, 4}.issubset(
                    item.get("id") for item in items if isinstance(item, dict)):
                state["reward_packages_seen"] = True
                schedule(127, {"cmd": 8, "pg": 1, "vn": [4, 2, 3, 1]}, 0.8, "reward packages")
                return True
        elif (gui_id == 127 and data.get("o") == 1 and state["final_reward_at"]
              and not state["reward_cleanup_done"]
              and time.monotonic() - state["final_reward_at"] < 30):
            state["reward_cleanup_done"] = True
            state["reward_cleanup_due"] = time.monotonic() + 1.4
            api.log("[TUTORIAL] закрытие финального экрана Добычи поставлено в очередь")
            return True
        elif gui_id == 128 and state["stage"] == 30 and data.get("o") == 1:
            schedule(128, {"c": 2}, 3.1, "reward viewed")
            return True
        elif gui_id == 73 and state["stage"] == 30:
            if data.get("bcc") == 0 and "cc" in data:
                schedule(73, {"cs": 2, "t": 2, "type": 1}, 4.9, "case start")
                return True
            if data.get("t") == 2 and isinstance(data.get("pr"), list):
                schedule(73, {"bt1": data["pr"], "t": 3}, 5.5, "case reveal")
                return True
            if data.get("bcc") == 1:
                schedule(73, {"d": 1, "t": 4}, 1.4, "case close")
                return True
        elif gui_id == 31 and state["stage"] == 24:
            if data.get("g") == 1 and data.get("p_max") in (50, 100):
                schedule(31, {"t": 1}, 9.1, "mine dig")
                return True
            if data.get("g") == 2:
                schedule(31, {"s": 1}, 0.8, "mine dig confirm")
                return True
        elif gui_id == 87 and data.get("id") in (23, 21, 22, 24, 2, 3):
            if data["id"] in (22, 24):
                state["medkit_hint_seen"] = True
            api.log(f"[TUTORIAL] hint id={data['id']} received at stage={state['stage']}")
            schedule(87, {"c": 1}, 1.8 if data["id"] == 22 else 0.15 if data["id"] == 24
                     else 1.3 if data["id"] == 3 else 0.8, "hint close")
            return True
        elif gui_id == 3 and state["stage"] == 2 and data.get("m") == 100000:
            schedule(3, {"r": 8, "t": 1}, 1.0, "kiosk meal")
            return True
        elif gui_id == 10 and state["stage"] == 4 and "Вызов транспорта" in str(data.get("c", "")):
            schedule(10, {"r": 1, "i": "1.", "l": 0}, 0.8, "tutorial car")
            return True
        elif gui_id == 65 and state["stage"] >= 7 and data.get("t") == 2:
            schedule(65, {"b": 1, "t": 2}, 1.2, "uncle call answer")
            return True
        elif gui_id == 114 and state["stage"] >= 7:
            duration = data.get("d", 1)
            api.log(f"[TUTORIAL] uncle line stage={state['stage']} duration={duration}")
            schedule(114, {"c": 1}, min(30.0, max(0.5, float(duration))) if isinstance(duration, (int, float)) else 1.0, "uncle call line")
            return True
        elif gui_id == 28 and state["stage"] == 12:
            schedule(28, {"t": 1, "d": "FF840410", "m": -1}, 4.8, "tutorial styling")
            return True
        elif gui_id == 2 and state["stage"] == 14:
            schedule(2, {"f": 1, "t": 0, "v": int(data.get("m", 0))}, 1.1, "tutorial refuel")
            return True
        elif (gui_id == 33 and state["stage"] == 9 and data.get("o") == 1
              and isinstance(data.get("it"), list) and 22 in data["it"]):
            schedule(33, {"ga": 22, "os": 1, "s": 1, "t": 19}, 3.0, "medkit use")
            return True
        return False

    def send_repeat_pickup():
        now = time.monotonic()
        if (not state["repeat_pickup"] or state["stage"] not in (8, 10, 16, 17, 18, 19, 24) or state["paused"]
                or (state["stage"] in (8, 18) and state["medkit_sent_at"])
                or (state["stage"] == 18 and state["repair_reply"])
                or state["repeat_pickup_count"] >= (6 if state["stage"] == 24 else 30)
                or now - state["repeat_pickup_last"] < 0.3):
            return
        target = ((1547.13, 414.24) if state["stage"] in (8, 18) else
                  (2241.57, -1783.60) if state["stage"] == 16 else
                  (2241.66, -1796.44) if state["stage"] == 17 else
                  (540.51, 515.35) if state["stage"] == 24 else (1544.05, 416.30))
        if state["stage"] in (8, 18):
            pos = state["onfoot_pos"]
            if (pos is None or math.dist(pos[:2], target) > 1.6
                    or abs(pos[2] - 1001.04) > 2
                    or now - state["near_pickup_since"] < 0.1):
                return
        near = [(math.dist(pos[:2], target), pickup_id)
                for pickup_id, pos in state["pickups"].items()]
        if near and min(near)[0] < 3:
            pickup_id = min(near)[1]
            api.send_br_rpc(BrRpc.PICKED_UP_PICKUP, struct.pack("<I", pickup_id))
            state["repeat_pickup_last"] = now
            state["repeat_pickup_count"] += 1
            if state["repeat_pickup_count"] in (1, 5):
                api.log(f"[TUTORIAL] pickup {pickup_id} count={state['repeat_pickup_count']} stage={state['stage']} pos={state['onfoot_pos']}")

    def on_rpc(rpc_id, payload):
        if (state["stage"] in (8, 18) and state["medkit_sent_at"]
                and time.monotonic() - state["medkit_sent_at"] < 4.0):
            api.log(f"[TUTORIAL] post-purchase RPC {rpc_id} len={len(payload)} head={payload[:16].hex()}")

        if rpc_id == BrRpc.SCR_DIALOG_BOX and state["stage"] == 4:
            dialog = parse_show_dialog(payload)
            if dialog and "Вызов транспорта" in dialog["dialog_title"]:
                schedule(10, {"r": 1, "i": "1.", "l": 0}, 0.8, "tutorial car")
        elif rpc_id == BrRpc.SCR_DIALOG_BOX and state["stage"] == 18 and not state["medkit_sent_at"]:
            read_repair_dialog(parse_show_dialog(payload))
        elif rpc_id == BrRpc.SCR_DIALOG_BOX and state["stage"] == 8 and not state["medkit_sent_at"]:
            dialog = parse_show_dialog(payload)
            item = "2. Аптечка"
            if dialog and "Магазин 24/7" in dialog["dialog_title"] and item in dialog["dialog_info"]:
                state["shop_notice_due"] = time.monotonic() + 0.36
                state["repeat_pickup"] = True
                schedule(10, {"r": 1, "i": item, "l": 1},
                         1.42, "medkit purchase")
                send_repeat_pickup()
        elif rpc_id == BrRpc.SCR_DIALOG_BOX and state["stage"] == 16:
            dialog = parse_show_dialog(payload)
            if dialog and "Покупка канистры" in dialog["dialog_title"]:
                schedule(10, {"r": 1, "i": "", "l": -1}, 0.9, "canister purchase")
        elif rpc_id == BrRpc.SCR_DIALOG_BOX and state["stage"] == 24:
            dialog = parse_show_dialog(payload)
            if dialog and "Работа шахтера" in dialog["dialog_title"]:
                schedule(10, {"r": 1, "i": "", "l": -1}, 0.8, "mine job accept")
        elif rpc_id == BrRpc.SCR_DIALOG_BOX and state["stage"] == 25:
            dialog = parse_show_dialog(payload)
            if dialog and "Рабочий день - Завершен" in dialog["dialog_title"]:
                schedule(10, {"r": 1, "i": "", "l": -1}, 1.2, "mine day complete")
        elif rpc_id == BrRpc.SCR_DIALOG_BOX and state["stage"] in (29, 30):
            dialog = parse_show_dialog(payload)
            if dialog and "Награда" in dialog["dialog_title"]:
                schedule(10, {"r": 1, "i": "", "l": -1},
                         1.2 if state["stage"] == 29 else 1.4, "tutorial reward")
        elif rpc_id == BrRpc.CREATE_PICKUP and len(payload) >= 24:
            pickup_id, _, _, x, y, z = struct.unpack_from("<iiifff", payload)
            state["pickups"][pickup_id] = (x, y, z)
            send_repeat_pickup()
        elif rpc_id == BrRpc.DESTROY_PICKUP and len(payload) >= 4:
            state["pickups"].pop(struct.unpack_from("<I", payload)[0], None)
        elif rpc_id == BrRpc.SCR_SET_INTERIOR and state["stage"] == 12:
            if payload == b"\x01" and state["route_done"]:
                state["route_skip"] = True
                state["styling_exited"] = False
                api.log("[TUTORIAL] styling interior entered; vehicle route released")
            elif payload == b"\x00" and state["route_skip"]:
                state["styling_exited"] = True
                api.log("[TUTORIAL] styling interior exited")
        return False

    def on_samp(event):
        body = event.get("body", b"")
        if state["stage"] == 29 and state["skip_trip_accepted"] and not state["lost_car_fallback"]:
            if body[:1] == bytes([SampID.VEHICLE_SYNC]):
                state["lost_car_since"] = 0.0
            elif body[:1] == bytes([SampID.PLAYER_SYNC]) and len(body) >= 19:
                x, y, z = struct.unpack_from("<3f", body, 7)
                if (math.isfinite(x) and math.isfinite(y) and 15 < z < 60
                        and math.dist((x, y), (2768.04, -1994.95)) < 35):
                    now = time.monotonic()
                    state["lost_car_since"] = state["lost_car_since"] or now
                    if now - state["lost_car_since"] >= 2.0:
                        state["lost_car_fallback"] = state["route_skip"] = True
                        api.log("[TUTORIAL] car lost after skip; walk to uncle")
                else:
                    state["lost_car_since"] = 0.0
        if state["stage"] in (8, 18) and body[:1] == bytes([SampID.PLAYER_SYNC]) and len(body) >= 19:
            state["onfoot_pos"] = struct.unpack_from("<3f", body, 7)
            pos = state["onfoot_pos"]
            if math.dist(pos[:2], (1547.13, 414.24)) <= 1.6 and abs(pos[2] - 1001.04) <= 2:
                if not state["near_pickup_since"]:
                    state["near_pickup_since"] = time.monotonic()
                    api.log(f"[TUTORIAL] shop position synchronized pos={pos}")
            else:
                state["near_pickup_since"] = 0.0
                if (state["repeat_pickup_count"] and not state["medkit_sent_at"]
                        and math.dist(pos[:2], (1547.13, 414.24)) > 2.0):
                    state["repeat_pickup_count"] = 0
                    state["repeat_pickup_last"] = 0.0
                    api.log("[TUTORIAL] shop pickup retry reset after stepping away")
            send_repeat_pickup()
            return False
        route_stage = (13 if state["stage"] == 14 and state["route_done"] else
                       20 if state["stage"] in (20, 21, 22) and not state["skip_trip_accepted"] else
                       22 if state["stage"] in (22, 23) and state["skip_trip_accepted"] else
                       28 if state["stage"] in (28, 29) and not state["skip_trip_accepted"] else
                       29 if state["stage"] == 29 and state["skip_trip_accepted"] else
                       state["stage"])
        if (route_stage not in routes or state["route_skip"] or body[:1] != bytes([SampID.VEHICLE_SYNC])
                or len(body) < 38):
            return False
        route = routes[route_stage]
        vehicle = struct.unpack_from("<H", body, 1)[0]
        now = time.monotonic()
        if not state["route_start"]:
            start_pos = struct.unpack_from("<3f", route[0][1], 25)
            car_pos = struct.unpack_from("<3f", body, 25)
            distance = math.dist(start_pos, car_pos)
            stale_after_transition = ((route_stage == 13 and state["styling_exited"])
                                      or (route_stage == 15 and state["fuel_route_complete"])
                                      or (route_stage in (22, 29) and now >= state["skip_warp_due"] > 0))
            if distance > 5 and not stale_after_transition:
                if route_stage not in (22, 29):
                    state["route_skip"] = True
                    api.log(f"[TUTORIAL] route skipped: car starts {distance:.1f} m away")
                return False
            if distance > 5:
                api.log(f"[TUTORIAL] route {route_stage} uses confirmed transition; native vehicle sync is stale by {distance:.1f} m")
            state["route_start"] = now
            state["route_vehicle"] = vehicle
            api.log(f"[TUTORIAL] car route started vehicle={vehicle} frames={len(route)}")
        if vehicle != state["route_vehicle"]:
            state["route_skip"] = True
            api.log("[TUTORIAL] route stopped: vehicle changed")
            return False
        elapsed = max(0.0, (state["paused_at"] or now) - state["route_start"])
        target = max(0, bisect_right(route_times[route_stage], elapsed * 1.25) - 1)
        if route_stage == 7 and not state["stage7_call_sent"]:
            target = min(target, len(route) - 50)
        # Keep consecutive vehicle sync frames when the timer falls behind.
        state["route_index"] = min(target, state["route_index"] + 2, len(route) - 1)
        packet = bytearray(route[state["route_index"]][1])
        struct.pack_into("<H", packet, 1, vehicle)
        vx, vy, vz = struct.unpack_from("<3f", packet, 37)
        speed = 0.0 if state["paused"] else 1.25
        struct.pack_into("<3f", packet, 37, vx * speed, vy * speed, vz * speed)
        api.send_to_br(packet, reliability=BrRel.UNRELIABLE_SEQUENCED)
        if now - state["route_log"] >= 2.0:
            x, y, z = struct.unpack_from("<3f", packet, 25)
            api.log(f"[TUTORIAL] car route {state['route_index'] + 1}/{len(route)} x={x:.2f} y={y:.2f} z={z:.2f}")
            state["route_log"] = now
        if state["route_index"] == len(route) - 1 and not state["route_done"]:
            state["route_done"] = True
            if route_stage == 13:
                state["fuel_route_complete"] = True
            api.log("[TUTORIAL] car route arrived at " +
                    {7: "store", 12: "styling", 13: "fuel station", 15: "fuel exit",
                     20: "skip trip", 22: "mine", 28: "return trip",
                     29: "uncle"}[route_stage])
        return True

    events.on("OnCommand", on_command)
    events.on("OnRpcBRReceive", on_rpc)
    events.on("OnPacketBRReceive", on_packet)
    events.on("OnPacketSAMPReceive", on_samp)
