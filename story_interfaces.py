"""Stage-scoped snapshots for menus which have no dedicated PyRakBR callback."""
import math
import re
import time
from dataclasses import dataclass, field

from story_gps import point
from story_guard import task_key
from story_routes import routes
from story_styling import LATE_LINES, LINES, TutorialGarage, line_duration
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
SLAVA_OFFER = "нажмите 'ответить' для ответа на звонок дяди славы."
VEHICLE_GUIDE_STAGES = {"parking", "enter_first", "start_engine", "enter_style_car",
                         "enter_second_car", "enter_return_car"}
GUIDE_PACKETS = {"2": "interface_tutorial_hint_close", "21": "interface_vehicle_hint_close",
                 "22": "interface_medkit_hint_close", "24": "interface_tutorial_hint_close"}
VEHICLE_GUIDE_DELAY = 2.7


@dataclass
class StoryPrompt:
    kind: str
    label: str
    values: tuple
    sent: bool = field(default=False, compare=False)
    due: float = field(default=0, compare=False)
    expires: float | None = field(default=None, compare=False)
    attempts: int = field(default=0, compare=False)
    accepted: bool = field(default=False, compare=False)

    def send(self, api):
        if self.kind == "line":
            return api.session.send_json(114, {"c": 1}, packet_name="interface_npc_dialog_response")
        if self.kind in ("shop_progress", "style_goal", "style_progress"):
            return api.session.send_json(13, {"b": self.values[1], "s": -1, "t": 1},
                                         packet_name="interface_notification_response")
        if self.kind == "guide":
            if self.due and self.values[0] in GUIDE_PACKETS:
                name = GUIDE_PACKETS[self.values[0]]
                return api.session.send_json(KIOSK_GUIDE_INTERFACE, {"c": 1}, packet_name=name)
            return close_tutorial_guide(api)
        if self.kind == "call":
            return api.send_call_notification_response(notification_type=self.values[0], button=1)
        source, button = self.values
        return api.send_notification_response(c=13, notification_type=1, notification_s=source, button=button)


class StoryMenus:
    def __init__(self):
        self.stage = None
        self.reset()

    def reset(self):
        self.menu = self.source = None
        self.prompts = {}
        self.garage = TutorialGarage()
        self.slava_answered = False
        self.call_deadline = None
        self.hidden_at = None
        self.answering = None
        self.sending_line = None
        self.line_counts = {}
        self.free_prize_seconds = None
        self.rewards = []
        self.cases = []
        self.prizes = []
        self.inventory = None
        self.inventory_open = False
        self.personal_inventory = False
        self.medkit_notice = False
        self.shop_call_wait = False

    def enter(self, stage):
        self.hidden_at = None
        if self.stage != stage:
            # The car guide is sent just BEFORE the task changes from parking
            # to boarding. The medkit guide arrives while still on medkit_buy.
            guide = self.prompts.get("guide")
            progress = self.prompts.get("shop_progress") if stage == "medkit_buy" else None
            keep_inventory = (self.stage, stage) in {("medkit_buy", "medkit_use"), ("medkit_use", "exit_shop")}
            keep_call = self.stage == "exit_shop" and stage == "enter_style_car"
            # The new caption may arrive before send_json(114) returns.
            # Preserve only the final station reply across that boundary.
            pending = self.sending_line
            handoff = (stage == "canister" and self.station_call_started and pending is not None
                       and pending.values == ("leave_fuel", len(LATE_LINES["leave_fuel"]) - 1))
            previous = self.inventory, self.inventory_open, self.personal_inventory
            old_call = self.slava_answered, self.line_counts, self.prompts
            healed = self.stage == "medkit_use" and stage == "exit_shop" and self.medkit_notice
            # The fuel GUI and the quest caption can arrive in either order.
            fuel = self.menu if self.stage == "drive_fuel" and stage == "refuel" else None
            source = self.source
            self.reset()
            self.stage = stage
            self.medkit_notice = healed
            if keep_inventory:
                self.inventory, self.inventory_open, self.personal_inventory = previous
            if keep_call:
                self.slava_answered, self.line_counts, prompts = old_call
                self.prompts.update({k: v for k, v in prompts.items() if k in ("line", "call")})
            if keep_call or handoff:
                self.sending_line = pending
            if progress and not progress.sent:
                self.prompts["shop_progress"] = progress
            if fuel is not None:
                self.menu, self.source = dict(fuel), source
            if stage and stage != "gift" and guide is not None:
                related = (guide.values[0], stage) in (("22", "medkit_use"), ("24", "exit_second_shop"),
                                                      ("21", "enter_first"), ("21", "start_engine"))
                if related or (not guide.due and not guide.sent):
                    self.prompts["guide"] = guide

    @property
    def context_active(self):
        # The task HUD hides for phone calls, the foreman's tour and farewell.
        return bool(self.stage and (self.hidden_at is None or time.monotonic() - self.hidden_at <= 30))

    @property
    def station_call_started(self):
        return (self.stage == "leave_fuel" and self.call_deadline is not None
                and time.monotonic() < self.call_deadline
                and ("line" in self.prompts or self.line_counts.get(self.stage, 0) > 0))

    @property
    def station_call_complete(self):
        return self.station_call_started and self.line_counts.get(self.stage) == len(LATE_LINES["leave_fuel"])

    @property
    def station_walk_ready(self):
        # The server can close one subtitle before sending the next one.
        return self.station_call_started and self.line_counts.get(self.stage, 0) > 0

    @property
    def late_call_status(self):
        if self.stage not in LATE_LINES or not self.slava_answered:
            return None
        if self.call_deadline is None:
            return "Дядя Слава · ответ на звонок не подтверждён"
        if time.monotonic() >= self.call_deadline:
            return "Дядя Слава · за 30 секунд разговор не подтверждён"
        count, total = self.line_counts.get(self.stage, 0), len(LATE_LINES[self.stage])
        if count == total:
            return "Дядя Слава · разговор завершён, жду следующее задание"
        return f"Дядя Слава · реплика {count + 1}/{total}"

    @property
    def shop_guide_pending(self):
        guide = self.prompts.get("guide")
        # Hint 24 keeps the second exit locked until its own close event.
        return bool(guide and guide.due and (not guide.sent or guide.values[0] in ("21", "24")))

    def shop_destination(self, xyz):
        if (self.shop_call_wait and point(xyz)
                and math.dist(xyz, routes()["drive_shop.vehicle"]["points"][-1]) <= 35):
            self.shop_call_wait = False

    def shop_instruction(self, text):
        if not self.shop_call_wait:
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
        now = time.monotonic()
        guide = self.prompts.get("guide")
        if (guide and guide.values[0] == "21" and guide.sent and now >= guide.due and frozen is not None):
            # This client-side guide sometimes has no close echo. Retry only
            # while it still blocks the player or the sender refused it.
            if guide.accepted and frozen is False:
                self.prompts.pop("guide")
            elif guide.attempts < 3:
                guide.sent = False
        for name in ("guide", "call", "line", "shop_progress", "style_goal", "style_progress",
                     "notice_2", "notice_1", "notice_0"):
            prompt = self.prompts.get(name)
            if prompt and not prompt.sent and now >= prompt.due:
                if name == "line" and self.sending_line is not None:
                    continue
                if name == "call" and self.stage in LATE_LINES and (
                        not self.context_active or now > prompt.expires):
                    self.prompts.pop("call")
                    continue
                if name == "line" and self.stage in LATE_LINES and (
                        self.call_deadline is None or now >= self.call_deadline):
                    continue
                if name == "call" and self.stage in ("exit_shop", "enter_style_car") and interior != 0:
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
        if (self.stage in ("medkit_use", "exit_shop") and data.get("o") == 1
                and not data.get("c") and data.get("t") == 3 and not data.get("k")
                and text == MEDKIT_NOTICE):
            self.medkit_notice = True
        if closed:
            progress = self.prompts.get("shop_progress")
            if progress and (button is None or button == progress.values[1]):
                self.prompts.pop("shop_progress")
            if button in (None, 0):
                for key in ("style_goal", "style_progress"):
                    if key in self.prompts and not self.prompts[key].sent:
                        self.prompts.pop(key)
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
        info = data.get("t") == 3 and not data.get("k") and text in STORY_NOTICES
        if type(source) is int and info:
            if self.stage == "drive_style" and source == -1 and button == 0:
                # The server uses button 0 on both banners. The native
                # acknowledgements have distinct delays and response values.
                goal = text == "цель изменена"
                if not goal and (text != "прогресс сохранен" or not self.garage.arrived):
                    return
                key = "style_goal" if goal else "style_progress"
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
            # The gift controller owns its own post-debit hint.
            if self.stage == "gift":
                return
            if closed:
                live = self.prompts.get("guide")
                if live and ("id" not in data or str(data["id"]) == live.values[0]):
                    self.prompts.pop("guide")
            elif opening:
                key, page = data.get("id"), data.get("page", 0)
                # The kiosk tracks its own close and food-menu retries.
                if self.stage == "kiosk" and str(key) == str(FOOD_GUIDE_ID):
                    self.prompts.pop("guide", None)
                    return
                if ((self.stage in ("medkit_buy", "medkit_use") and str(key) != "22") or
                        (self.stage in ("repair_buy", "exit_second_shop") and str(key) != "24") or
                        (self.stage in VEHICLE_GUIDE_STAGES and key != 21) or
                        (self.stage == "drive_fuel" and key != 2)):
                    self.prompts.pop("guide", None)
                    return
                if ((type(key) is int and 0 <= key < 2**31 or isinstance(key, str) and GUIDE_ID.fullmatch(key))
                        and type(page) is int and page >= 0):
                    # ID 21 can span two pages, but its close covers the entire guide.
                    self._show("guide", f"Закрытие подсказки {key}", str(key), 0 if key == 21 else page)
                    guide = self.prompts["guide"]
                    if not guide.due:
                        if str(key) == "22" and self.stage in ("medkit_buy", "medkit_use"):
                            guide.due = time.monotonic() + 2.9
                        elif str(key) == "24" and self.stage in ("repair_buy", "exit_second_shop"):
                            guide.due = time.monotonic() + 3
                        elif key == 21 and self.stage in VEHICLE_GUIDE_STAGES:
                            guide.due = time.monotonic() + VEHICLE_GUIDE_DELAY
                        elif key == 2 and self.stage == "drive_fuel":
                            guide.due = time.monotonic() + 3
                else:
                    self.prompts.pop("guide", None)
        elif interface == getattr(ids, "CALL_NOTIFICATION", None):
            header = task_key(data.get("h"))
            caller = CALLERS.get(header)
            text = task_key(data.get("s")).replace("звонок от ", "звонок ")
            if self.stage in LATE_LINES:
                # Only the actual Slava offer can start one of these five calls.
                # Any replacement invalidates the previously observed button.
                if (not opening or not self.context_active or self.slava_answered
                        or header != "дядя слава" or not isinstance(data.get("s", ""), str)
                        or text not in ("", SLAVA_OFFER, "звонок дяди славы")
                        or task_key(data.get("b")) != "ответить"
                        or type(data.get("t")) is not int or not 0 <= data["t"] <= 255):
                    self.prompts.pop("call", None)
                    return
                self._show("call", "Ответ на звонок Дяди Славы", data["t"], header)
                if self.prompts["call"].expires is None:
                    self.prompts["call"].expires = time.monotonic() + 10
                return
            if not (opening or closed):
                return
            if (opening and self.stage != "kiosk" and caller and task_key(data.get("b")) == "ответить"
                    and (any(s in text for s in caller[1]) or
                         (header == "дядя слава" and self.stage in ("drive_shop", "exit_shop", "enter_style_car")) or
                         (not text and header == "дядя слава" and self.stage in LINES))
                    and type(data.get("t")) is int and 0 <= data["t"] <= 255):
                if self.garage.arrived and (not self.garage.closed or self.garage.failed
                                            or header != "дядя слава" or self.slava_answered):
                    return
                if self.stage in ("drive_shop", "exit_shop", "enter_style_car") and self.slava_answered:
                    return
                self._show("call", "Ответ на звонок " + caller[0], data["t"], header)
                if self.garage.closed and not self.prompts["call"].due:
                    self.prompts["call"].due = time.monotonic() + 1
            else:
                self.prompts.pop("call", None)
        elif interface == getattr(ids, "DIALOG_NPC", None):
            if not opening:
                self.prompts.pop("line", None)
            else:
                stage = "after_paint" if self.garage.closed else self.stage
                if stage == "enter_style_car":
                    stage = "exit_shop"
                index = self.line_counts.get(stage, 0)
                # The next subtitle can be delivered by the previous send.
                # Schedule it now, but don't acknowledge it before that send succeeds.
                if self.sending_line and self.sending_line.values == (stage, index):
                    index += 1
                if stage == "drive_shop":
                    self.shop_instruction(data.get("t"))
                duration = line_duration(stage, index, data)
                if duration and (stage == "drive_style" or self.slava_answered):
                    if stage == "drive_shop":
                        self.shop_call_wait = False
                    self._show("line", f"Завершение реплики Славы {index + 1}/{len(LINES[stage])}", stage, index)
                    if not self.prompts["line"].due:
                        self.prompts["line"].due = time.monotonic() + duration
                elif not duration:
                    self.prompts.pop("line", None)
        elif interface == getattr(ids, "NOTIFICATION", None):
            self._notice(data, closed)

    def start_prompt(self, prompt):
        # A game reply can arrive synchronously while the sender is running.
        # Arm the call before sending, so that a new destination clears it.
        prompt.sent = True
        if prompt.kind == "line":
            self.sending_line = prompt
        if prompt.kind == "guide" and prompt.values[0] == "21" and prompt.due:
            prompt.attempts += 1
            prompt.accepted = False
            prompt.due = time.monotonic() + VEHICLE_GUIDE_DELAY
        if prompt.kind == "call" and prompt.values[1] == "дядя слава":
            self.answering = prompt
            self.slava_answered = True
            self.shop_call_wait = self.stage == "drive_shop"

    def sent_prompt(self, prompt, *, accepted=True):
        """Return True only for a successful final reply that raced the canister task."""
        if prompt is self.sending_line:
            self.sending_line = None
            if self.stage == "canister":
                return accepted
            if not accepted:
                self.prompts.pop("line", None)
                return False
            stage, index = prompt.values
            self.line_counts[stage] = index + 1
        if prompt is self.answering:
            # The call banner can close before send_call_notification_response
            # returns. A new quest clears answering and cancels this deadline.
            self.answering = None
            if accepted and self.stage in LATE_LINES:
                self.call_deadline = time.monotonic() + 30
        prompt.accepted = accepted
        return False

    def _inventory(self, data):
        # A partial change is not a fresh list. Never use a pre-move slot or
        # open /inv over a trade window. Only a new personal snapshot unlocks use.
        action = data.get("t")
        if data.get("c") == 1 or data.get("o") == 0 or data.get("open") is False or action in (16, 34):
            self.inventory_open = self.personal_inventory = False
            self.inventory = None
        elif action == 17 or type(data.get("i", 0)) is not int or data.get("i", 0) != 0:
            self.inventory_open = True
            self.personal_inventory = False
            self.inventory = None
        elif data.get("o") == 1:
            self.inventory_open = self.personal_inventory = True
            rows = data.get("it")
            self.inventory = (list(rows) if isinstance(rows, list)
                              and self.stage in ("medkit_buy", "medkit_use", "canister_use", "repair_use") else None)
        elif "it" in data or (action is not None and action not in (20, 33)):
            self.inventory = None

    def receive(self, interface, data, ids):
        closed = data.get("c") == 1 and data.get("o") != 1
        if interface in (KIOSK_GUIDE_INTERFACE, getattr(ids, "CALL_NOTIFICATION", None)) and data.get("o") == 0:
            closed = True
        if interface == getattr(ids, "QUEST_TASK", None):
            if data.get("o") == 1:
                self.hidden_at = None
            elif (closed or data.get("o") == 0) and self.hidden_at is None:
                self.hidden_at = time.monotonic()
            return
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
