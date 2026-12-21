"""Fuel, live station/mine pickups and receipts from RakSAMP's Slava route."""
import math
import re
import time

from game_interaction import sync_standing
from story_gps import point
from story_guard import task_key
from story_reference_routes import tracks


# The mine is interior 1 in the reference and 3 in the other recording.
# Check the actual position as well as the interior and model on every use.
PICKUPS = {
    "canister": ("canister", 1650, "Канистра"),
    "uniform": ("locker", 1275, "Рабочая форма"),
    "quit_mine": ("foreman", 1275, "Прораб"),
    "exit_mine": ("mine_exit", 1318, "Выход из шахты"),
}
MINE_DIALOGS = {"uniform": "locker", "deliver_ore": "belt", "quit_mine": "belt"}


def near(position, route, radius):
    return position is not None and math.dist(position, tracks()[route]["points"][-1]) <= radius


def pickup_at(api, stage):
    route, model, _ = PICKUPS[stage]
    interior = api.getbotinterior()
    pos = point(api.getbotposition())
    if (type(interior) is not int or interior not in ((0,) if stage == "canister" else (1, 3))
            or not near(pos, route, 2)):
        return None
    rows = api.getallpickups()
    if not isinstance(rows, dict):
        return None
    match = None
    for pid, row in rows.items():
        if (type(pid) is not int or pid < 0 or not isinstance(row, dict)
                or row.get("model_id") != model or row.get("spawn_type") != 23):
            continue
        xyz = point([row.get(axis) for axis in "xyz"])
        if near(xyz, route, 2) and math.dist(pos, xyz) <= 1.5:
            if match is not None:
                return None
            match = pid, xyz
    return match


class TutorialWork:
    pickup_stages = frozenset(PICKUPS)

    def __init__(self):
        self.stage = None
        self.report = {}
        self.dialog = None
        self.pickups = {}
        self.native_fuel = False
        self.fuel_offer = None

    def enter(self, stage, *, station_call_complete=False):
        if stage == self.stage:
            return
        if (self.stage, stage) != ("drive_fuel", "refuel"):
            self.native_fuel = False
            self.fuel_offer = None
        if stage == "canister":
            self.report["station_call_complete"] = station_call_complete is True
        for old, new, flag in (("refuel", "leave_fuel", "fuel_next_task"),
                               ("canister", "enter_shop", "canister_next_task"),
                               ("repair_buy", "exit_second_shop", "repair_next_task"),
                               ("uniform", "deliver_ore", "ore_task_seen")):
            if (self.stage, stage) == (old, new):
                self.report[flag] = True
        self.stage = stage
        self.dialog = None

    def shown(self, dialog_id, style, title, info, button1, button2):
        if self.stage == "canister" or self.stage in MINE_DIALOGS:
            self.dialog = dict(dialog_id=dialog_id, dialog_style=style, dialog_title=title,
                               dialog_info=info, dialog_button1=button1, dialog_button2=button2)

    def dialog_sent(self, stage):
        # A synchronous server response can already have displayed another
        # dialog. Record the original request without clearing the new one.
        flag = {"canister": "fuel_canister_requested", "repair_buy": "shop_repair_requested",
                "uniform": "mine_job_requested", "deliver_ore": "mine_end_requested",
                "quit_mine": "mine_end_requested"}.get(stage)
        if flag:
            self.report[flag] = True

    def dialog_allowed(self, api, stage, dialog):
        """Only the worker’s live show event can authorize a cached GetDialog result."""
        if stage != "canister" and stage not in MINE_DIALOGS:
            return True
        if (stage != self.stage or not self.dialog or not isinstance(dialog, dict)
                or any(dialog.get(k) != v for k, v in self.dialog.items())
                or not api.is_connected() or api.getbotsyncstate() != "onfoot"
                or api.getbottargetposition() is not None):
            return False
        pos = point(api.getbotposition())
        if stage == "canister":
            pump = self.pickups.get(stage)
            return bool(self.report.get("station_call_complete") and pump and pos
                        and api.getbotinterior() == 0 and math.dist(pos, pump) <= 1.5)
        return api.getbotinterior() in (1, 3) and near(pos, MINE_DIALOGS[stage], 5)

    def pickup_tick(self, api, stage, *, current, send=None):
        if stage != self.stage or stage not in PICKUPS:
            return "Жду подтверждения задания"
        if stage == "canister" and not self.report.get("station_call_complete"):
            return "Канистра · нет подтверждения всех трёх реплик Славы на АЗС"
        label = PICKUPS[stage][2]
        if stage in self.pickups:
            if self.pickups[stage] is None:
                return f"{label} · запрос не подтверждён, повтор отключён"
            return f"{label} · жду ответа игры"
        match = pickup_at(api, stage)
        if not match:
            return f"{label} · жду единственную активную точку рядом"
        pid, pos = match
        if not sync_standing(api, pos, 1.5, inside=stage != "canister"):
            return f"{label} · жду остановки на метке"
        # Sync may stream a different object, open a menu or change the task.
        if pickup_at(api, stage) != match or self.stage != stage or not current():
            return f"{label} · точка или задание изменились"
        self.pickups[stage] = None
        self.dialog = None
        result = send(api, pid, label, "pickup") if send else api.SendPickup(pid)
        if result is False:
            return f"{label} · запрос отклонён, повтор отключён"
        self.pickups[stage] = pos
        return f"{label} · взаимодействие с точкой ID {pid} отправлено"

    def ui(self, interface, data):
        if not isinstance(data, dict):
            return
        if interface == 2 and self.stage in ("drive_fuel", "refuel"):
            self._fuel_menu(data)
        elif (interface == 87 and self.stage in ("repair_buy", "exit_second_shop")
              and self.report.get("repair_hint_requested") and data.get("c") == 1
              and data.get("o") != 1 and data.get("id", 24) == 24):
            self.report["repair_hint_closed"] = True
        elif interface == 31 and self.stage == "uniform" and data.get("o") == 1 and not data.get("c"):
            if data.get("g") == 1 and task_key(data.get("p_title")) == "раскопка руды":
                start, end, size = (data.get(k) for k in ("p_start", "p_max", "p_max_bar"))
                if all(type(x) is int for x in (start, end, size)) and 0 <= start < end <= size <= 10000:
                    self.report.update(mine_start=start, mine_target=end, mine_scale=size, mine_wait_input=False)
            elif data.get("g") == 2 and "mine_scale" in self.report:
                self.report["mine_wait_input"] = True

    def _fuel_menu(self, data):
        self.fuel_offer = None
        self.native_fuel = False
        if data.get("o") != 1 or data.get("c") or data.get("open") is False:
            return
        heading = re.sub(r"\[/?color(?:=#[a-f0-9]{6})?\]", "", task_key(data.get("h")))
        match = re.fullmatch(r"рекомендуемый тип топлива: (92|95|98|100)", heading)
        if not match:
            return
        self.native_fuel = True
        self.report["recommended_octane"] = int(match[1])
        prices, limit, grade, mode = (data.get(k) for k in ("ma", "m", "r", "v"))
        if (match[1] != "95" or type(grade) is not int or grade != 1 or type(mode) is not int or mode != 1
                or type(limit) is not int or not 1 < limit <= 500
                or not isinstance(prices, list) or len(prices) != 5
                or type(prices[grade]) is not int or not 0 <= prices[grade] <= 25
                or data.get("currency", "RUB_GAME") != "RUB_GAME"
                or any(data.get(k) for k in ("premium", "donate", "disabled"))
                or not data.get("enabled", True) or not data.get("available", True)):
            return
        liters = min(5, limit - 1)
        total = prices[grade] * liters
        if "total" in data and (type(data["total"]) is not int or data["total"] != total):
            return
        self.fuel_offer = time.monotonic(), liters, total

    def fuel_tick(self, api, actions, *, current):
        """Both fuel adapters use the same request flag, including on send failure."""
        if "fuel_liters" in self.report:
            return f"АЗС · по квитанции {self.report['fuel_liters']} л за {self.report['fuel_cost']} руб."
        if actions.fuel_requested:
            if "fuel_requested_liters" in self.report:
                return "АЗС · жду квитанцию"
            return "АЗС · запрос уже был, повтор отключён"
        offer = self.fuel_offer
        if self.stage != "refuel" or not offer:
            return "АЗС · жду предложение АИ-95 с подтверждённой ценой"
        opened, liters, cost = offer
        if not 0 <= time.monotonic() - opened <= 10:
            return "АЗС · предложение устарело"
        if (not api.is_connected() or api.getbotsyncstate() != "vehicle" or api.getbotinterior() != 0
                or not near(point(api.getbotposition()), "fuel", 6) or api.getbottargetposition() is not None):
            return "АЗС · жду остановки у колонки"
        cap = actions.config.get("fuel_max_cost", 5000)
        if type(cap) is not int or cap <= 0 or cost > cap:
            return "АЗС · сумма превышает лимит или лимит не задан"
        money = api.getbotmoney()
        if type(money) is not int or money < cost:
            return "АЗС · недостаточно средств или баланс неизвестен"
        if (not current() or self.stage != "refuel" or self.fuel_offer is not offer
                or actions.disconnected or actions.fuel_requested):
            return "АЗС · меню изменилось или управление приостановлено"
        actions.fuel_requested = True
        if not api.session.send_json(2, dict(f=1, t=0, v=liters), packet_name="interface_tutorial_fuel"):
            return "АЗС · запрос отклонён, повтор отключён"
        self.report["fuel_requested_liters"] = liters
        return f"АЗС · запрошено {liters} л АИ-95, жду квитанцию"

    def game_text(self, text):
        if self.stage not in ("refuel", "leave_fuel"):
            return
        line = str(text)
        if "РЎ" in line:
            try:
                line = line.encode("cp1251").decode("utf8")
            except UnicodeError:
                return
        line = task_key(re.sub(r"~[a-z]~", " ", line))
        match = re.fullmatch(r"сумма: ([0-9]{1,6}) rub литров: ([0-9]{1,4})", line)
        if match and int(match[2]) > 0:
            self.report.update(fuel_cost=int(match[1]), fuel_liters=int(match[2]))

    def message(self, text):
        if self.stage == "deliver_ore":
            match = re.fullmatch(r"вы доставили руду ([0-9]{1,5}) кг", task_key(text))
            if match:
                self.report["ore_delivered_kg"] = int(match[1])
        elif self.stage in ("quit_mine", "exit_mine"):
            match = re.fullmatch(r"ваш рабочий день завершен\. было добыто ([0-9]{1,5}) кг\. руды "
                                 r"и заработано ([0-9]{1,8}) рублей\.", task_key(text))
            if match:
                self.report.update(shift_ore_kg=int(match[1]), shift_rubles=int(match[2]))
