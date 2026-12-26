"""Stage-scoped snapshots for menus which have no dedicated PyRakBR callback."""
import math
import re
import time
from dataclasses import dataclass, field

from story_gps import point
from story_guard import task_key
from story_medkit import packed_medkit
from story_drive import POINTS, ride_offer
from story_station import StationStop, tutorial_offer
from story_styling import LATE_CALLS, LINES, TutorialGarage, line_duration
from story_kiosk import FOOD_GUIDE_ID, GUIDE_ID, KIOSK_GUIDE_INTERFACE, close_tutorial_guide

FUEL_STAGES = {"drive_fuel", "refuel"}
TITLES = {
    "drive_style": {"стайлинг центр", "стайлинг-центр"},
    **{stage: {"заправка", "азс"} for stage in FUEL_STAGES},
    "uniform": {"раскопка руды"},
}

CALLERS = {
    "дядя слава": ("Дяди Славы", ("звонок дяди славы",)),
    "дядя михалыч": ("Дяди Михалыча", ("звонок дяди михалыча", "звонок михалыча")),
    "михалыч": ("Михалыча", ("звонок дяди михалыча", "звонок михалыча")),
}
MEDKIT_NOTICE = "вы использовали аптечку. здоровье пополнено на 60 единиц"
STORY_NOTICES = {"цель изменена", "прогресс сохранен", MEDKIT_NOTICE}
SHOP_CALL_STAGES = {"drive_shop", "exit_shop", "enter_style_car"}
REPAIR_STAGES = {"repair_buy", "exit_second_shop"}
REPAIR_NOTICE_KEYS = {"цель изменена": "shop_goal", "прогресс сохранен": "shop_progress"}
MAX_REPAIR_CLOSES = 3  # per guide page, including explicit reopens
TIMED_GUIDES = {
    "21": ({"parking", "enter_first", "start_engine"}, 2.7),
    "22": ({"medkit_buy", "medkit_use"}, 1.2),
    "24": (REPAIR_STAGES, 2.64),  # video 05:40.559–05:43.202
    "2": ({"drive_fuel"}, 3),
}


@dataclass(slots=True)
class StoryPrompt:
    kind: str
    label: str
    values: tuple
    sent: bool = field(default=False, compare=False)
    due: float = field(default=0, compare=False)
    attempts: int = field(default=0, compare=False)

    def send(self, api):
        if self.kind == "line":
            return api.session.send_json(114, {"c": 1}, packet_name="interface_npc_dialog_response")
        if (self.kind in ("shop_progress", "shop_goal")
                or (self.kind.startswith("notice_") and self.values[0] == -1 and self.due)):
            return api.session.send_json(13, {"b": self.values[1], "s": -1, "t": 1},
                                         packet_name="interface_notification_response")
        if self.kind == "guide":
            if self.due and self.values[0] == "21":
                return api.session.send_json(KIOSK_GUIDE_INTERFACE, {"c": 1}, packet_name="interface_vehicle_hint_close")
            if self.due and self.values[0] in ("2", "22", "24"):
                name = "interface_medkit_hint_close" if self.values[0] == "22" else "interface_tutorial_hint_close"
                return api.session.send_json(KIOSK_GUIDE_INTERFACE, {"c": 1}, packet_name=name)
            return close_tutorial_guide(api)
        if self.kind == "call":
            if self.values[1] == "дядя слава":
                return api.session.send_json(65, {"b": 1, "t": self.values[0]},
                                             packet_name="interface_call_notification_response")
            return api.send_call_notification_response(notification_type=self.values[0], button=1)
        source, button = self.values
        return api.send_notification_response(c=13, notification_type=1, notification_s=source, button=button)


class StoryMenus:
    __slots__ = ("awaiting_shop_hud", "call_deadline", "cases", "depart_at",
                 "free_prize_seconds", "garage", "inventory", "inventory_at",
                 "inventory_open", "line_counts", "medkit_notice", "menu",
                 "personal_inventory", "prizes", "prompts", "repair_closes",
                 "repair_walk_at", "return_call", "rewards", "ride_offer",
                 "sent_guides", "shop_call_wait", "shop_error", "shop_hidden",
                 "slava_answered", "source", "stage", "station", "walk_to_car_at")

    def __init__(self):
        self.stage = None
        self.station = StationStop()
        self.sent_guides = set()
        self.reset()

    def reset(self):
        self.menu = self.source = None
        self.prompts = {}
        self.garage = TutorialGarage()
        self.slava_answered = False
        self.line_counts = {}
        self.free_prize_seconds = None
        self.rewards = []
        self.cases = []
        self.prizes = []
        self.inventory = None
        self.inventory_at = None
        self.inventory_open = False
        self.personal_inventory = False
        self.medkit_notice = False
        self.shop_call_wait = False
        self.shop_hidden = False
        self.awaiting_shop_hud = False
        self.return_call = False
        self.walk_to_car_at = None
        self.repair_walk_at = None
        self.repair_closes = {}
        self.depart_at = None
        self.shop_error = None
        self.ride_offer = None
        self.call_deadline = None

    def enter(self, stage):
        if self.stage != stage:
            if stage == "drive_fuel":
                self.station = StationStop()
            if stage == "canister":
                self.station.canister_task(time.monotonic())
            # The car guide is sent just BEFORE the task changes from parking
            # to boarding. The medkit guide arrives while still on medkit_buy.
            guide = self.prompts.get("guide")
            progress = self.prompts.get("shop_progress") if stage == "medkit_buy" else None
            # The inventory may arrive before the use task. The exit task
            # ends that interaction even when the game sends no close event.
            keep_inventory = self.stage == "medkit_buy" and stage == "medkit_use"
            keep_call = (self.stage in ("exit_shop", "enter_style_car")
                         and stage in ("enter_style_car", "drive_style")
                         and (self.return_call or "call" in self.prompts or self.slava_answered))
            # The canister caption can race the last timed line or its send callback.
            station_call = (self.stage == "leave_fuel" and stage == "canister"
                            and self.slava_answered and self.station.task_seen and not self.station.call_done)
            call_error = self.shop_error
            repair_exit = self.stage == "repair_buy" and stage == "exit_second_shop"
            repair_closes = self.repair_closes
            if self.stage in REPAIR_STAGES and not repair_exit:
                guide = None
            repair_walk_at = self.repair_walk_at
            walk_to_car_at = self.walk_to_car_at
            previous = self.inventory, self.inventory_open, self.personal_inventory
            answered, counts, prompts = self.slava_answered, self.line_counts, self.prompts
            healed = self.stage == "medkit_use" and stage == "exit_shop" and self.medkit_notice
            # The fuel GUI and the quest caption can arrive in either order.
            fuel = self.menu if self.stage == "drive_fuel" and stage == "refuel" else None
            source = self.source
            self.reset()
            self.stage = stage
            if repair_exit:
                # The caption can arrive before the hint, or during its close.
                self.shop_error = call_error
                self.repair_walk_at = repair_walk_at or time.monotonic() + 0.59
                self.repair_closes = repair_closes
                self.prompts.update({k: v for k, v in prompts.items() if k in REPAIR_NOTICE_KEYS.values()})
            self.medkit_notice = healed
            if keep_inventory:
                self.inventory, self.inventory_open, self.personal_inventory = previous
            if keep_call or station_call:
                self.slava_answered, self.line_counts = answered, counts
                self.prompts.update({k: v for k, v in prompts.items() if k in ("line", "call")})
                self.return_call = keep_call and self.line_counts.get("exit_shop", 0) < len(LINES["exit_shop"])
                self.shop_error = call_error
                if keep_call:
                    self.walk_to_car_at = walk_to_car_at
            if progress and not progress.sent:
                self.prompts["shop_progress"] = progress
            if fuel is not None:
                self.menu, self.source = dict(fuel), source
            if stage and guide is not None:
                related = repair_exit or (guide.values[0], stage) == ("22", "medkit_use")
                if guide.values[0] == "21" and stage in TIMED_GUIDES["21"][0]:
                    related = True
                if related or (not guide.due and not guide.sent):
                    self.prompts["guide"] = guide

    def before_repair_purchase(self):
        # A close may have no echo. The same guide ID/page can open again
        # as a consequence of buying the kit, even before the next task.
        if self.stage == "repair_buy":
            guide = self.prompts.get("guide")
            if guide and guide.sent:
                self.prompts.pop("guide")
            self.repair_walk_at = None

    @property
    def shop_guide_pending(self):
        guide = self.prompts.get("guide")
        # A stale guide may cover the cashier before the purchase. Don't
        # require a close echo or a new task before allowing the first /buy.
        if self.stage in REPAIR_STAGES:
            if not guide or not guide.sent:
                return guide is not None
            return (guide.values[0] == "24" and
                    (self.repair_walk_at is None or time.monotonic() < self.repair_walk_at))
        return bool(guide and guide.due and (not guide.sent
                    or (guide.values[0] == "21" and time.monotonic() < guide.due)))

    def shop_destination(self, xyz):
        if (self.slava_answered and self.shop_call_wait and point(xyz)
                and math.dist(xyz, POINTS["first_shop"][-1]) <= 35):
            self.shop_call_wait = False

    def shop_quest(self, visible):
        if self.stage != "drive_shop":
            return
        self.shop_hidden = not visible
        if visible:
            self.shop_call_wait = False
            self.awaiting_shop_hud = False
        elif not self.slava_answered:
            self.shop_call_wait = True

    @property
    def departing(self):
        return (self.stage == "enter_second_car" and self.depart_at is not None
                and time.monotonic() >= self.depart_at and not self.shop_error)

    def trip_wait(self):
        """Pause for the first call and for restoration of a hidden quest HUD."""
        if self.shop_error:
            return self.shop_error
        if self.stage == "exit_second_shop" and self.repair_walk_at is not None and time.monotonic() < self.repair_walk_at:
            return "24/7 · ремонтный набор куплен, готовлюсь к выходу"
        if self.walk_to_car_at is not None and time.monotonic() < self.walk_to_car_at:
            return "24/7 · ответил Славе, готовлюсь подойти к машине"
        if self.stage in LATE_CALLS and self.call_deadline is not None:
            if time.monotonic() >= self.call_deadline:
                return "Истекло время звонка Дяди Славы · жду задание игры"
            # Both calls after the repair kit continue while the car is moving.
            if self.departing or (self.stage == "drive_arzamas" and self.slava_answered):
                return None
            if self.line_counts.get(self.stage, 0) < len(LINES[self.stage]):
                return "Разговор с Дядей Славой · жду следующую реплику"
        if self.stage != "drive_shop":
            return None
        if self.shop_call_wait:
            return ("24/7 · жду указания Славы или метку магазина после звонка" if self.slava_answered
                    else "24/7 · жду звонка Дяди Славы по пути к магазину")
        if self.awaiting_shop_hud:
            return "24/7 · жду возвращения задания после звонка Славы"

    def shop_instruction(self, text):
        if not self.slava_answered or not self.shop_call_wait:
            return
        line = task_key(text)
        if not line.startswith("дядя слава:"):
            return
        if ("аккуратней там за рулем" in line and "чтоб ни царапины" in line
                or ("магазин" in line
                    and re.search(r"\b(езжай|езжайте|поезжай|поезжайте|отправляйся|отправляйтесь|продолжай|продолжайте|ехать|отправиться)\b", line)
                    and not re.search(r"\b(не|нельзя|остановись|остановитесь|погоди|подожди)\b", line))):
            self.shop_call_wait = False

    @property
    def slava_call(self):
        call = self.prompts.get("call")
        return call.values[0] if call else None

    def _show(self, key, label, *values):
        # Duplicate open packets are common. A close followed by a new open,
        # a new guide ID, or the next page must each get their own response.
        prompt = StoryPrompt(key, label, values)
        if self.prompts.get(key) != prompt:
            self.prompts[key] = prompt

    def next_prompt(self, interior=None, *, frozen=None):
        if self.shop_error:
            return None
        for name in ("guide", "call", "line", "shop_progress", "shop_goal", "notice_2", "notice_1", "notice_0"):
            prompt = self.prompts.get(name)
            retry_vehicle = (name == "guide" and prompt and prompt.values[0] == "21" and self.stage not in REPAIR_STAGES
                             and frozen is True and prompt.attempts < 3)
            if prompt and (not prompt.sent or retry_vehicle) and time.monotonic() >= prompt.due:
                if (name == "call" and (self.stage in ("exit_shop", "enter_style_car") or self.return_call)
                        and interior != 0):
                    continue
                if name == "call" and self.garage.arrived:
                    if not self.garage.closed or self.garage.failed or interior != 0:
                        continue
                return prompt
        return None

    def _notice(self, data, closed):
        # Several banners can coexist. Acknowledge only the known FTUE text,
        # never the affirmative button on a purchase or skip-quest offer.
        button, source = data.get("b"), data.get("s")
        text = task_key(data.get("i")).rstrip(".")
        if self.stage in REPAIR_STAGES:
            # Only acknowledge the two informational FTUE banners. A button
            # reused by an offer must also invalidate the previous banner.
            kind = REPAIR_NOTICE_KEYS.get(text)
            if (closed or data.get("o") != 1 or data.get("c") or data.get("k")
                    or data.get("t") != 3 or type(source) is not int or source != -1
                    or type(button) is not int or not 0 <= button < 2**31):
                kind = None
            for name in REPAIR_NOTICE_KEYS.values():
                live = self.prompts.get(name)
                if (live and name != kind and (closed and button is None or button == live.values[1])):
                    self.prompts.pop(name)
            if kind:
                self._show(kind, "24/7 · " + text, source, button)
            return
        if (self.stage in ("medkit_use", "exit_shop") and data.get("o") == 1
                and not data.get("c") and data.get("t") == 3 and not data.get("k")
                and text == MEDKIT_NOTICE):
            self.medkit_notice = True
        if closed:
            progress = self.prompts.get("shop_progress")
            if progress and (button is None or button == progress.values[1]):
                self.prompts.pop("shop_progress")
        elif (self.stage == "drive_shop" and text == "прогресс сохранен" and data.get("o") == 1
              and data.get("t") == 3 and not data.get("k") and source == -1
              and type(button) is int and 0 <= button < 2**31):
            self._show("shop_progress", "24/7 · подтверждение сохранения прогресса", source, button)
            if not self.prompts["shop_progress"].due:
                self.prompts["shop_progress"].due = time.monotonic() + 1.9
            return
        if closed and button is None:
            for key in list(self.prompts):
                if key.startswith("notice_"):
                    self.prompts.pop(key)
            return
        if type(button) is not int or button not in (0, 1, 2):
            return
        key = f"notice_{button}"
        if closed:
            self.prompts.pop(key, None)
            return
        if data.get("o") != 1:
            return
        engine = (self.stage in ("enter_first", "start_engine") and data.get("t") == 5
                  and data.get("k") == ">>" and text == "двигатель автомобиля выключен")
        info = data.get("t") == 3 and not data.get("k") and text in STORY_NOTICES
        if type(source) is int and (engine or info):
            if self.stage == "drive_style" and info and source == -1 and button == 0:
                goal = text == "цель изменена"
                self._show(key, "Закрытие подсказки · " + text, source, int(goal))
                if not self.prompts[key].due:
                    self.prompts[key].due = time.monotonic() + (3 if goal else 3.5)
            else:
                self._show(key, "Закрытие подсказки · " + text, source, button)
        else:
            self.prompts.pop(key, None)

    def _receive_prompt(self, interface, data, ids, closed):
        if not self.stage:
            return
        opening = data.get("o") == 1 and not data.get("c")
        if interface == KIOSK_GUIDE_INTERFACE:
            if closed:
                live = self.prompts.get("guide")
                if (live and ("id" not in data or str(data["id"]) == live.values[0])
                        and (self.stage not in REPAIR_STAGES or data.get("page", live.values[1]) == live.values[1])):
                    self.prompts.pop("guide")
            elif opening:
                key, page = data.get("id"), data.get("page", 0)
                # The kiosk tracks its own close and food-menu retries.
                if self.stage == "kiosk" and str(key) == str(FOOD_GUIDE_ID):
                    self.prompts.pop("guide", None)
                    return
                if self.stage not in REPAIR_STAGES and any(
                        self.stage in stages and str(key) != expected
                        for expected, (stages, _) in TIMED_GUIDES.items()):
                    self.prompts.pop("guide", None)
                    return
                if (self.stage not in REPAIR_STAGES and str(key) in self.sent_guides
                        and self.stage in TIMED_GUIDES[str(key)][0]):
                    return
                if ((type(key) is int and 0 <= key < 2**31 or isinstance(key, str) and GUIDE_ID.fullmatch(key))
                        and type(page) is int and page >= 0):
                    self._show("guide", f"Закрытие подсказки {key}", str(key), page)
                    guide = self.prompts["guide"]
                    if (self.stage in REPAIR_STAGES and not guide.sent
                            and self.repair_closes.get(guide.values, 0) >= MAX_REPAIR_CLOSES):
                        self.shop_error = f"24/7 · подсказка {key} снова открылась, повтор отключён"
                        return
                    timing = TIMED_GUIDES.get(str(key))
                    if not guide.due and timing and self.stage in timing[0]:
                        guide.due = time.monotonic() + timing[1]
                else:
                    self.prompts.pop("guide", None)
        elif interface == getattr(ids, "CALL_NOTIFICATION", None):
            if self.stage == "canister" or not (opening or closed):
                return
            header = task_key(data.get("h"))
            caller = CALLERS.get(header)
            text = task_key(data.get("s")).replace("звонок от ", "звонок ")
            if (opening and self.stage != "kiosk" and caller and task_key(data.get("b")) == "ответить"
                    and (any(s in text for s in caller[1]) or
                         (header == "дядя слава" and self.stage in ("drive_shop", "exit_shop", "enter_style_car")) or
                         (not text and header == "дядя слава" and self.stage in LINES))
                    and type(data.get("t")) is int and 0 <= data["t"] <= 255):
                if self.garage.arrived and (not self.garage.closed or self.garage.failed
                                            or header != "дядя слава" or self.slava_answered):
                    return
                if self.stage in SHOP_CALL_STAGES | LATE_CALLS or self.return_call or self.stage == "leave_fuel":
                    if self.slava_answered:
                        return
                    if header != "дядя слава":
                        self.prompts.pop("call", None)
                        return
                self._show("call", "Ответ на звонок " + caller[0], data["t"], header)
                if self.stage == "enter_second_car" and not self.prompts["call"].due:
                    self.prompts["call"].due = time.monotonic() + 2.57
                if self.garage.closed and not self.prompts["call"].due:
                    self.prompts["call"].due = time.monotonic() + 1
            else:
                self.prompts.pop("call", None)
        elif interface == getattr(ids, "DIALOG_NPC", None):
            if closed:
                self.prompts.pop("line", None)
            elif opening:
                stage = "after_paint" if self.garage.closed else self.stage
                if stage == "enter_style_car" or self.return_call:
                    stage = "exit_shop"
                elif stage == "canister" and self.station.task_seen and not self.station.call_done:
                    stage = "leave_fuel"
                index = self.line_counts.get(stage, 0)
                if stage == "drive_shop":
                    self.shop_instruction(data.get("t"))
                duration = line_duration(stage, index, data)
                if duration and (stage == "drive_style" or self.slava_answered):
                    if stage == "drive_shop":
                        self.shop_call_wait = False
                    elif stage == "leave_fuel" and index == 0:
                        self.station.first_line = True
                    self._show("line", f"Реплика Славы {index + 1}/{len(LINES[stage])}", stage, index)
                    if not self.prompts["line"].due:
                        self.prompts["line"].due = time.monotonic() + duration
                elif not duration and stage not in ("drive_shop", "exit_shop"):
                    self.prompts.pop("line", None)
        elif interface == getattr(ids, "NOTIFICATION", None):
            if self.stage in ("drive_mine", "return_final"):
                # A progress toast can arrive while we are still braking.
                if (closed and data.get("b", 0) == 0) or data.get("s") == 71 or data.get("b") == 0:
                    self.ride_offer = ride_offer(data, time.monotonic())
            self._notice(data, closed)

    def start_prompt(self, prompt):
        # A game reply can arrive synchronously while the sender is running.
        # Arm the call before sending, so that a new destination clears it.
        prompt.sent = True
        if prompt.kind == "guide" and self.stage in REPAIR_STAGES:
            self.repair_closes[prompt.values] = self.repair_closes.get(prompt.values, 0) + 1
        elif prompt.kind == "guide" and prompt.due:
            prompt.attempts += 1
            if prompt.values[0] == "21":
                prompt.due = time.monotonic() + 2.7
            self.sent_guides.add(prompt.values[0])
        elif prompt.kind == "call" and prompt.values[1] == "дядя слава":
            self.slava_answered = True
            if self.stage in LATE_CALLS:
                self.call_deadline = time.monotonic() + 30
            if self.stage == "leave_fuel":
                self.station.answered(time.monotonic())
            self.return_call = self.return_call or self.stage in ("exit_shop", "enter_style_car")
            self.shop_call_wait = self.stage == "drive_shop"
        elif prompt.kind == "line":
            # The server may deliver the next line before send_json returns.
            stage, index = prompt.values
            self.line_counts[stage] = index + 1
            if stage in LATE_CALLS and index + 1 == len(LINES[stage]):
                self.call_deadline = None
            if stage == "drive_shop" and self.shop_hidden:
                self.awaiting_shop_hud = True
            if stage == "exit_shop" and index + 1 == len(LINES[stage]):
                self.return_call = False

    def sent_prompt(self, prompt):
        if prompt.kind == "guide" and prompt.values[0] == "24" and self.stage in REPAIR_STAGES:
            self.repair_walk_at = time.monotonic() + 0.59
        if prompt.kind == "call" and self.stage == "enter_second_car" and prompt.values[1] == "дядя слава":
            # PCAP 525.564 answer, 526.066 departure during Slava's first line.
            self.depart_at = time.monotonic() + 0.50
        if prompt.kind == "call" and self.return_call and prompt.values[1] == "дядя слава":
            # First step on foot at 309.122 s, after the answer at 308.395 s.
            self.walk_to_car_at = time.monotonic() + 0.7
        if prompt.kind == "line" and prompt.values == ("leave_fuel", len(LINES["leave_fuel"]) - 1):
            # The purchase task can arrive in the send callback.
            self.station.finished(time.monotonic())

    def failed_prompt(self, prompt, message):
        if self.stage in REPAIR_STAGES:
            if prompt.kind in REPAIR_NOTICE_KEYS.values():
                return
            if prompt.kind == "guide":
                self.shop_error = message + " · повтор отключён"
                return
        if (self.prompts.get(prompt.kind) is prompt and prompt.kind == "guide"
                and prompt.values[0] == "21" and prompt.attempts < 3):
            prompt.sent = False
            prompt.due = time.monotonic() + 2.7
            return
        # A destination caption may replace the boarding caption during send.
        shop_call = ((prompt.kind == "call" and self.return_call)
                     or (prompt.kind == "line" and prompt.values[0] == "exit_shop"))
        if (self.prompts.get(prompt.kind) is prompt
                and (shop_call or self.stage in SHOP_CALL_STAGES | LATE_CALLS | {
                    "parking", "enter_first", "start_engine", "medkit_buy", "medkit_use",
                    "repair_buy", "exit_second_shop", "drive_fuel", "leave_fuel", "canister"})
                and prompt.kind in ("guide", "call", "line", "shop_progress")):
            self.shop_error = message + " · повтор отключён"

    def _inventory(self, data):
        # A partial change is not a fresh list. Never use a pre-move slot or
        # open /inv over a trade window. Only a new personal snapshot unlocks use.
        action = data.get("t")
        # Only an open event identifies the window type via "i". A late
        # item update can also contain "i" without opening any window.
        window_type = data.get("i", 0)
        nonpersonal = type(window_type) is not int or window_type != 0
        if data.get("c") == 1 or data.get("o") == 0 or data.get("open") is False or action in (16, 34):
            self.inventory_open = self.personal_inventory = False
            self.inventory = None
        elif action == 17 or (data.get("o") == 1 and nonpersonal):
            self.inventory_open = True
            self.personal_inventory = False
            self.inventory = None
        elif data.get("o") == 1:
            self.inventory_open = self.personal_inventory = True
            rows = data.get("it")
            # The server can repeat the same personal inventory while the slot
            # is held. Keep the same snapshot until a change, close or trade.
            if (self.stage == "medkit_use" and rows == self.inventory
                    and packed_medkit(rows) is not None and packed_medkit(self.inventory) is not None):
                return
            self.inventory = (list(rows) if isinstance(rows, list)
                              and self.stage in ("medkit_buy", "medkit_use", "canister_use", "repair_use") else None)
            self.inventory_at = time.monotonic() if self.stage == "medkit_use" else None
        elif nonpersonal or "it" in data or (action is not None and action not in (20, 33)):
            self.inventory = None
        if self.inventory is None:
            self.inventory_at = None

    def receive(self, interface, data, ids):
        closed = data.get("c") == 1 and data.get("o") != 1
        if interface == 2 and self.stage in FUEL_STAGES:
            self.station.offer = tutorial_offer(data, time.monotonic())
        if interface in (KIOSK_GUIDE_INTERFACE, getattr(ids, "CALL_NOTIFICATION", None)) and data.get("o") == 0:
            closed = True
        if self.stage == "drive_style" and interface == 28:
            if self.garage.arrived and not self.garage.closed:
                self.slava_answered = False
                self.prompts.pop("call", None)
                self.prompts.pop("line", None)
            self.garage.palette(data, time.monotonic())
            return
        self._receive_prompt(interface, data, ids, closed)
        if interface == ids.INVENTORY:
            self._inventory(data)
        elif interface == ids.REWARD and closed:
            self.rewards = []
        elif interface == ids.CASES and self.stage == "gift":
            if closed:
                self.cases, self.prizes = [], []
            elif data.get("t") == 1 and isinstance(data.get("cc"), list):
                # The engine's CaseMenuOpen callback retains only id and count.
                # Preserve the title and any price from this exact ownership list.
                self.cases = [dict(case_id=row.get("id"), count=row.get("cot"),
                                   name=row.get("name", row.get("n", row.get("title"))),
                                   price=row.get("price", 0), paid=row.get("paid", False))
                              for row in data["cc"] if isinstance(row, dict)]
                self.prizes = []
        if self.stage not in TITLES or interface in (ids.REWARD, ids.CASES, ids.INVENTORY, ids.SHOP_FOOD):
            return
        body = data.get("menu", data)
        if (closed or data.get("open") is False or not isinstance(body, dict)
                or body.get("open") is False or body.get("c") == 1):
            if interface == self.source:
                self.menu = self.source = None
            return
        title = task_key(body.get("title", data.get("title")))
        opening = data.get("o") == 1 or data.get("open") is True or body.get("open") is True
        if opening or title or self.source != interface:
            if title not in TITLES[self.stage]:
                if self.source == interface:
                    self.menu = self.source = None
                return
            if not opening and self.source != interface:
                return
            if opening or self.source != interface:
                self.menu = {}
            self.source = interface
        if self.menu is None:
            return
        new = dict(self.menu)
        # Never reuse a previous total with a changed selection or quantity.
        if "currency" in data or any(k in body for k in (
                "selected_id", "selected", "liters", "unit_price", "recommended", "currency")):
            new.pop("total", None)
        new.update(body, open=True)
        if title:
            new["title"] = title
        if "currency" in data and ("currency" not in body or data["currency"] != "RUB_GAME"):
            new["currency"] = data["currency"]
        if self.stage in FUEL_STAGES:
            if data.get("premium") or data.get("donate") or data.get("disabled"):
                new["disabled"] = True
            for key in ("recommended", "selected"):
                value = new.get(key)
                if str(value) in ("92", "95", "98", "100"):
                    new[key] = "АИ-" + str(value)
        if self.stage == "uniform":
            # Never refresh the timestamp of an earlier pointer on an unrelated update.
            if body.get("phase") == "timing" and not all(
                    k in body for k in ("pointer", "green_start", "green_end", "round_id", "press")):
                new["phase"] = None
            if body.get("phase") in ("digging", "timing", "success", "failed"):
                new["sampled_at"] = time.monotonic()
            elif "progress" in body:
                new["phase"] = "digging"
        self.menu = new

    def controls(self, api, menu, draws):
        return MenuControls(api, menu, draws, lambda: self.menu is menu)


class MenuControls:
    """Use a native adapter when present, otherwise only explicitly linked live TextDraws."""
    __slots__ = ("api", "current", "menu", "textdraws")

    def __init__(self, api, menu, textdraws, current):
        self.current = current
        self.api = api
        self.menu = menu
        self.textdraws = textdraws

    def __getattr__(self, name):
        return getattr(self.api, name)

    def _button(self, control, labels):
        if not self.current() or not isinstance(control, dict):
            return None
        key = control.get("textdraw_id")
        if type(key) is not int or key < 0:
            return None
        text, offered = self.textdraws.get(key, ("", False))
        if not offered or task_key(text) not in labels:
            return None
        live = self.api.gettextdraw(key)
        if not live or not live.get("selectable") or task_key(live.get("text")) != task_key(text):
            return None
        return key

    def _click(self, control, labels):
        key = self._button(control, labels)
        if key is None or not self.current():
            return False
        return self.api.sendClickTextdraw(key) is not False

    def _color(self, color_id):
        rows = [r for r in self.menu.get("colors", []) if isinstance(r, dict) and r.get("id") == color_id]
        return rows[0] if len(rows) == 1 else None

    def _grade(self, grade):
        grades = self.menu.get("grades")
        return grades.get(grade) if isinstance(grades, dict) else None

    def ready(self, action, choice):
        if action == "color":
            return self._button(self._color(choice), {"черный", "черный цвет", "#000000"}) is not None
        if action == "fill":
            return self._button(self.menu.get("full_tank"), {"полный бак", "до полного"}) is not None
        if action == "grade":
            return self._button(self._grade(choice), {task_key(choice)}) is not None
        if action in ("buy", "pay"):
            return self._button(self.menu.get(action), {"купить" if action == "buy" else "оплатить"}) is not None
        return False

    def select_story_color(self, color_id):
        return self._click(self._color(color_id), {"черный", "черный цвет", "#000000"})

    def buy_story_color(self, color_id, total):
        return self._click(self.menu.get("buy"), {"купить"})

    def select_story_fuel(self, grade):
        return self._click(self._grade(grade), {task_key(grade)})

    def fill_story_tank(self):
        return self._click(self.menu.get("full_tank"), {"полный бак", "до полного"})

    def pay_story_fuel(self, grade, liters, total):
        return self._click(self.menu.get("pay"), {"оплатить"})

    def get_story_mine_state(self):
        return self.menu if self.current() else None

    def press_story_mine_timing(self, round_id):
        if (not self.current() or self.menu.get("round_id") != round_id
                or not 0 <= time.monotonic() - self.menu["sampled_at"] <= 0.12):
            return "mine_not_sent"
        if not self._click(self.menu.get("press"), {"нажать", "ударить", "копать"}):
            return "mine_not_sent"
        return True
