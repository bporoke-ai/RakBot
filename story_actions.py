"""LevelUP actions. Fail closed on ambiguous UI, route or inventory data.
No teleport, no paid case opening, no automatic resumption.
"""
import json
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path
from game_interaction import CONTEXT_INTERACTION, standing_at, sync_standing
from story_guard import skip_label, task_key
from story_mine import MineController
from story_medkit import INVENTORY_WAIT, MedkitPress, MedkitUse, packed_medkit, read_health
from story_kiosk import GUIDE_MENU_WAIT, FOOD_GUIDE_ID, HINT_BUTTONS, KIOSK_GUIDE_INTERFACE, PRICE, food_choice, food_dialog_row, hint_button
from story_interfaces import MenuControls
from story_routes import routes
from story_shop import (EXIT_RETRY_DELAY, MEDKIT_COUNTER, REPAIR_BUY_DELAY, REPAIR_SELECT_DELAY,
                        REPAIR_LIST_TIMEOUT, REPAIR_OPEN_LIMIT, COUNTER_REACH, repair_counter,
                        SHOP_EXIT, SHOP_EXITS, at_cashier, cashier_marker, shop_object)
from story_station import PUMP_SETTLE, STATION, canister_contact, canister_pickup, near

BUY_TASKS = {"medkit_buy": ("аптечка",),
             "repair_buy": ("ремонтный набор",)}
SHOP_TITLE = "магазин 24/7"
MEDKIT_PRICE = 300
REPAIR_MAX_PRICE = 790
USE_ITEM = 19
STAGE_STATUS = {
    "approach": "Ищу Дядю Славу на спавне",
    "kiosk": "Ищу киоск рядом со спавном",
    "return_first": "Возвращаюсь к Дяде Славе",
    "parking": "Ищу метку парковки",
    "start_engine": "Жду посадки за руль для запуска двигателя",
    "medkit_buy": "Ищу прилавок с аптечкой в 24/7",
    "repair_buy": "Ищу прилавок с ремонтным набором в 24/7",
    "enter_shop": "Ищу вход в 24/7",
    "exit_shop": "Ищу выход из магазина",
    "exit_second_shop": "Ищу выход из магазина",
    "drive_style": "Ищу маршрут к стайлинг-центру",
    "refuel": "Жду меню заправки",
    "canister": "Ищу точку покупки канистры",
    "enter_mine": "Ищу вход в шахту и прораба",
    "uniform": "Жду предложения о работе шахтёром",
    "deliver_ore": "Ищу метку сдачи руды",
    "quit_mine": "Жду диалог с прорабом",
    "exit_mine": "Ищу выход из шахты",
    "gift": "Жду учебный подарок или список кейсов",
}
for car_stage in ("enter_first", "enter_style_car", "enter_second_car", "enter_return_car"):
    STAGE_STATUS[car_stage] = "Нужна посадка в сюжетный автомобиль"

ITEM_TASKS = {"medkit_use": ("medkit", "аптечка"),
              "canister_use": ("canister_item", "канистра с бензином"),
              "repair_use": ("repair_item", "ремонтный набор")}


def named_inventory_item(items, name, cfg):
    """Use only a unique server-provided name and explicit id/slot fields,
    or an independently verified item mapping. No icon/slot guessing."""
    if not isinstance(items, list) or not items:
        return None
    if name == "аптечка" and not isinstance(items[0], dict):
        return packed_medkit(items)
    mapped = isinstance(cfg, dict) and type(cfg.get("id")) is int
    id_keys = ("ga", "item_id", "id")
    slot_keys = ("s", "position", "slot")
    if mapped:
        id_key, slot_key = cfg.get("id_key"), cfg.get("slot_key")
        if not isinstance(id_key, str) or not isinstance(slot_key, str) or id_key == slot_key:
            return None
        id_keys, slot_keys = (id_key,), (slot_key,)
    match, occupied = None, set()
    for row in items:
        if not isinstance(row, dict):
            return None
        slots = [row[k] for k in slot_keys if k in row]
        if slots:
            if (any(type(x) is not int or x < 0 or x != slots[0] for x in slots)
                    or slots[0] in occupied):
                return None
            occupied.add(slots[0])
        ids = [row[k] for k in id_keys if k in row]
        names = [re.sub(r"\s*\(\s*[1-9]\d*\s*ед\.?\s*\)$", "", clean(row[k]))
                 for k in ("name", "title", "item_name", "n") if isinstance(row.get(k), str)]
        candidate = cfg["id"] in ids if mapped else name in names
        if not candidate:
            continue
        if (match is not None or not ids or not slots or any(n != name for n in names)
                or any(type(x) is not int or x <= 0 or x != ids[0] for x in ids)
                or any(type(row[k]) is not int or row[k] <= 0 for k in ("count", "quantity", "qty") if k in row)):
            return None
        match = ids[0], slots[0]
    if match and name == "аптечка" and match[1] >= 256:
        return None
    return match


def fuel_quote(menu, max_cost):
    """Normalized quote from a verified fuel-menu adapter, never video constants."""
    if (not isinstance(menu, dict) or menu.get("currency") != "RUB_GAME"
            or any(menu.get(k) for k in ("premium", "donate", "disabled"))
            or not menu.get("available", True) or not menu.get("enabled", True)):
        return None
    grade = menu.get("recommended")
    liters = menu.get("liters")
    unit_price = menu.get("unit_price")
    total = menu.get("total")
    if (grade not in ("АИ-92", "АИ-95", "АИ-98", "АИ-100", "ДТ")
        or any(type(x) is not int or x <= 0 for x in (liters, unit_price, total, max_cost))
        or liters > 200 or total != liters * unit_price or total > max_cost):
        return None
    return grade, liters, total


def clean(value):
    return task_key(value).strip(" .:!")

def active_dialog(dialog):
    if not isinstance(dialog, dict) or dialog.get("dialog_id") in (None, -1, 65535):
        return False
    return not (dialog.get("dialog_id") == 0 and dialog.get("dialog_style") == 0
                and all(isinstance(dialog.get(k), str) and not dialog[k].strip()
                        for k in ("dialog_title", "dialog_info", "dialog_button1", "dialog_button2")))


def tutorial_case(name):
    return clean(name) in ("кейс 'бомжа'", "кейс бомжа")


def dialog_choice(stage, dialog, food_max_cost=100):
    if not active_dialog(dialog):
        return None
    title = clean(dialog.get("dialog_title"))
    body = str(dialog.get("dialog_info") or "")
    first = clean(dialog.get("dialog_button1"))
    second = clean(dialog.get("dialog_button2"))
    if any(skip_label(x) for x in (title, body, first, second)):
        return None
    style = dialog.get("dialog_style")
    if stage == "kiosk":
        if (title == "еда и голод" and style == 0
                and first in HINT_BUTTONS and not second
                and "инвентар" in clean(body) and "голод" in clean(body)):
            return {"r": 1, "i": ""}
        row = food_dialog_row(title, body, style, first, food_max_cost)
        return {"r": 1, "l": row} if row is not None else None
    if (stage == "parking" and title == "вызов транспорта" and first == "выбрать"
            and style in (2, 4, 5)):
        rows = body.splitlines()[int(style == 5):]
        # The free rental may be shown as two columns, with a row number in
        # the tablist, or with a separate "Вызвать" action. No paid extras.
        options = [i for i, row in enumerate(rows) if re.fullmatch(
            r"(?:\d+[.)]? )?(?:'ласточка дяди славы'|ласточка дяди славы) бесплатно(?: вызвать)?",
            clean(row))]
        return {"r": 1, "l": options[0]} if len(options) == 1 else None
    if stage in BUY_TASKS and title == SHOP_TITLE and first == "купить" and style in (2,4,5):
        rows = body.replace("\r\n","\n").split("\n")
        if style == 5:
            rows = rows[1:]
        matches = []
        for i, row in enumerate(rows):
            line = re.sub(r"^\d+[.)]\s*", "", clean(row))
            for product in BUY_TASKS[stage]:
                # RakSAMP also receives a list of product names without a
                # price column. If a price is supplied, keep checking it.
                if line == product:
                    matches.append(i)
                    continue
                if not line.startswith(product + " "):
                    continue
                price = PRICE.fullmatch(line[len(product):].strip())
                if not price:
                    return None
                cost = int(price[1])
                if (stage == "medkit_buy" and cost != MEDKIT_PRICE
                        or stage == "repair_buy" and not 0 < cost <= REPAIR_MAX_PRICE):
                    return None
                matches.append(i)
        if len(matches) == 1:
            return {"r":1,"l":matches[0]}
    if style == 0 and stage == "canister" and title == "покупка канистры":
        if (first == "да" and second == "нет" and re.fullmatch(
                r"канистра на этой заправке стоит 500\s*(?:руб(?:лей)?|₽)\.? вы хотите купить ее\??",
                clean(body))):
            # The game's Yes button sends row zero even for this message box.
            return {"r": 1, "l": 0, "i": ""}
    if style == 0 and stage == "uniform" and title == "работа шахтера":
        if first == "да" and second == "нет" and "устроиться" in clean(body) and "шахтер" in clean(body):
            return {"r":1,"i":""}
    if style == 0 and stage in ("deliver_ore","quit_mine") and title == "рабочий день - завершен":
        if first == "хорошо" and "рабочий день" in clean(body):
            return {"r":1,"i":""}
    if style == 0 and title == "награда" and first == "отлично":
        if (stage in ("return_final", "gift") and "награду за прохождение этапа обучения" in clean(body)
                and "кейс" in clean(body) and "бомжа" in clean(body)):
            return {"r":1,"i":""}
        if stage == "gift" and "награду за прохождение обучения" in clean(body):
            return {"r":1,"i":""}
    return None

def foreman_answer(stage, npc):
    if stage not in ("enter_mine", "uniform", "quit_mine") or not npc:
        return None
    name, body, buttons = npc
    if clean(name) != "прораб - кириллыч" or not isinstance(buttons, (list, tuple)):
        return None
    text = clean(body)
    if any(skip_label(x) for x in (name, body)) or any(
        not isinstance(b, dict) or skip_label(b.get("text")) for b in buttons):
        return None
    labels = [clean(b.get("text")) for b in buttons]
    wanted = None
    if stage in ("enter_mine", "uniform"):
        if labels == ["да"] and "устрою экскурсию" in text:
            wanted = "да"
        elif labels == ["за работу"] and "за работу" in text:
            wanted = "за работу"
        elif labels == ["далее"] and text:
            wanted = "далее"
    elif stage == "quit_mine" and len(labels) == 2 and set(labels) == {"уволиться", "остаться"}:
        if "хочешь уволиться" in text:
            wanted = "уволиться"
    if wanted is not None:
        b = buttons[labels.index(wanted)]
        if type(b.get("key")) is int and b["key"] >= 0:
            return b["key"]
    return None


def valid_point(p):
    return (isinstance(p, (list, tuple)) and len(p)==3 and
            all(type(x) in (int,float) and math.isfinite(x) for x in p))


@dataclass(frozen=True, slots=True)
class ShopDialog:
    stage: str
    fields: dict
    pickup: tuple | None
    shown_at: float

    def matches(self, stage, dialog):
        return self.stage == stage and all(dialog.get(k, "") == v for k, v in self.fields.items())


class StoryActions:
    kiosk_version = 4

    __slots__ = ("answered_dialog", "case_collected", "case_requested", "config",
                 "disconnected", "exit_attempts", "exit_next", "fresh_dialog",
                 "fuel_requested", "inventory_requested_at", "kiosk_delivered",
                 "medkit", "medkit_press", "mine", "order_file", "parking_called",
                 "pump_contact", "repair_before", "repair_requests",
                 "repair_retry_at", "repair_step_at", "sent", "sent_by_stage",
                 "stage", "status", "trace_food_request")

    def __init__(self, config=None):
        self.config = config or {}
        self.stage = None
        self.sent = set()
        self.sent_by_stage = {}
        self.status = "Ожидание этапа"
        self.mine = MineController()
        self.fuel_requested = False
        self.pump_contact = None
        self.fresh_dialog = None
        self.answered_dialog = None
        self.repair_step_at = None
        self.repair_requests = []
        self.repair_retry_at = 0.0
        self.repair_before = None
        self.parking_called = False
        self.exit_attempts = 0
        self.exit_next = 0.0
        self.order_file = None
        self.trace_food_request = None
        self.kiosk_delivered = None
        self.case_requested = False
        self.case_collected = False
        self.inventory_requested_at = None
        self.medkit_press = None
        self.medkit = None
        self.disconnected = False

    @classmethod
    def load(cls, *, levelup_story=False):
        try:
            config = json.loads(Path(__file__).with_name("story_action_config.json").read_text(encoding="utf-8"))
            if not isinstance(config, dict):
                return cls()
            kiosk = config.get("levelup_kiosk")
            if levelup_story and isinstance(kiosk, dict):
                for key in ("food_max_cost", "food_client_choice"):
                    if key in kiosk:
                        config[key] = kiosk[key]
            return cls(config)
        except (OSError,ValueError):
            return cls()

    def enter(self, stage):
        if self.stage != stage:
            if self.stage == "repair_buy":
                self.repair_before = self.repair_step_at = None
            self.cancel_medkit_press()
            self.stage = stage
            self.sent = self.sent_by_stage.setdefault(stage, set())
            self.inventory_requested_at = None
            if (self.fresh_dialog and self.fresh_dialog.stage != stage
                    and not (stage == "enter_shop" and self.fresh_dialog.stage == "repair_buy")):
                self.fresh_dialog = None
            self.pump_contact = None
            self.exit_attempts = 0
            self.exit_next = 0.0
            self.status = STAGE_STATUS.get(stage, "Жду метку задания")
            if stage in ("approach", "return_first") and self.order_file is not None:
                self.order_file.unlink(missing_ok=True)

    def disconnect(self):
        self.disconnected = True
        self.cancel_medkit_press()

    def cancel_medkit_press(self):
        press = self.medkit_press
        self.medkit_press = None
        if press and self.status == press.status:
            self.status = "Аптечка · выбор отменён"

    def _once(self, key, action, label, *, dialog_hint=False):
        if key in self.sent:
            return None
        self.sent.add(key) # no repeated purchase even if outcome is uncertain
        channel = "food_hint_dialog" if dialog_hint else key
        if key == "kiosk_guide_reopened":
            channel = "kiosk_guide_close"
        observer = (getattr(self, "analysis", None) if channel in
                    ("food_hint", "food_hint_draw", "food_hint_dialog", "kiosk_guide_close") else None)
        if observer is not None:
            observer.action(channel, "start")
        try:
            if key == "food_buy" and self.order_file is not None:
                # Reserve before handing off to the game. A transport error may
                # otherwise cause a second order on the next manual login.
                try:
                    self.order_file.touch(exist_ok=False)
                except FileExistsError:
                    self.status = "Киоск · ранее уже был запрос, проверьте покупку в игре"
                    return self.status
            result = action()
            if observer is not None:
                observer.action(channel, "fail" if result is False else "ok")
            if key == "food_buy" and result is False and self.order_file is not None:
                self.order_file.unlink(missing_ok=True)
        except Exception as exc:
            if observer is not None:
                observer.action(channel, "fail")
            self.status = label+" · ошибка "+type(exc).__name__+", повтор отключён"
            return self.status
        self.status = label+(" · запрос отклонён, повтор отключён" if result is False
                           else " · запрос отправлен, жду подтверждения")
        return self.status

    def shop_dialog_closed(self, *, manual_dialog=None, row=None):
        self.repair_before = None
        if self.fresh_dialog and self.fresh_dialog.stage == "repair_buy":
            self.fresh_dialog = None
        if (manual_dialog is not None and row is not None
                and dialog_choice("repair_buy", manual_dialog) == {"r": 1, "l": row}):
            # A manual purchase during the selection delay consumes the same
            # one-shot action as the automatic response.
            self.sent_by_stage.setdefault("repair_buy", set()).add("dialog")
            self.status = "24/7 · ремонтный набор выбран вручную, жду задания от игры"

    def shop_dialog_shown(self, stage, dialog_id, style, title, info, button1, button2, *, api=None):
        """A live show event can distinguish even two identical store lists."""
        previous = self.fresh_dialog
        self.fresh_dialog = None
        self.repair_step_at = None
        # A list opened at the second counter can precede the purchase task.
        # Only tick_dialog on repair_buy may act on it.
        if stage == "enter_shop" and clean(title) == SHOP_TITLE and api is not None and at_cashier(api):
            stage = "repair_buy"
        if dialog_id in (None, -1, 65535) or "dialog" in self.sent_by_stage.get(stage, ()):
            return
        pickup = None
        if stage == "repair_buy":
            if clean(title) != SHOP_TITLE:
                return
        elif stage == "canister" and clean(title) == "покупка канистры" and api is not None:
            # The quest and dialog can both arrive between two worker ticks,
            # before enter() or SendPickup. Bind the window to the live object.
            pickup = canister_contact(api)
            if not pickup:
                return
        else:
            return
        shown = dict(dialog_id=dialog_id, dialog_style=style, dialog_title=title,
                     dialog_info=info, dialog_button1=button1, dialog_button2=button2)
        if self.answered_dialog and all(self.answered_dialog.get(k, "") == v for k, v in shown.items()):
            self.answered_dialog = None
        elif stage == "repair_buy" and previous and previous.stage == stage and previous.fields == shown:
            self.fresh_dialog = previous
            return
        self.fresh_dialog = ShopDialog(stage, shown, pickup, time.monotonic())

    def pending_dialog(self, dialog):
        # GetDialog returns the last snapshot even after a successful response.
        if (self.stage != "kiosk" and self.answered_dialog
                and "dialog" in self.sent_by_stage.get("repair_buy", ())
                and active_dialog(dialog) and clean(dialog.get("dialog_title")) == SHOP_TITLE):
            # PyRakBR timestamps even an identical repeated shop snapshot.
            return any(dialog.get(k, "") != self.answered_dialog.get(k, "")
                       for k in dialog.keys() | self.answered_dialog.keys() if k != "updated_at")
        return active_dialog(dialog) and dialog != self.answered_dialog

    def tick_dialog(self, api, stage, dialog, *, current=lambda: True, station=None, before_repair_buy=None):
        if self.disconnected or not self.pending_dialog(dialog):
            return None
        self.enter(stage)
        fresh = self.fresh_dialog
        if stage == "enter_shop" and fresh and fresh.stage == "repair_buy":
            self.status = "24/7 · список открыт, жду задания купить ремонтный набор"
            return None
        if stage == "repair_buy" and "dialog" in self.sent:
            return None
        # PyRakBR updates GetDialog before the show callback. The first 24/7
        # reads this directly. Require a changed snapshot after opening the counter,
        # since GetDialog can still hold the list used to buy the medkit.
        before = self.repair_before
        if (stage == "repair_buy" and before is not None and not (fresh and fresh.matches(stage, dialog))
                and dialog != before and at_cashier(api)
                and dialog_choice(stage, dialog) and api.GetDialog() == dialog
                and self.repair_before is before and self.fresh_dialog is fresh):
            self.shop_dialog_shown(stage, dialog["dialog_id"], dialog["dialog_style"],
                                   dialog["dialog_title"], dialog["dialog_info"],
                                   dialog["dialog_button1"], dialog.get("dialog_button2", ""))
            fresh = self.fresh_dialog
        if stage in ("canister", "repair_buy"):
            if not fresh or not fresh.matches(stage, dialog):
                self.status = "Жду новый диалог от игры у точки покупки"
                return None
            if stage == "canister" and (station is None or not station.can_buy):
                self.status = "АЗС · жду окончания звонка и задания купить канистру"
                return None
            if stage == "canister" and (api.getbottargetposition() is not None
                                        or canister_contact(api) != fresh.pickup):
                self.status = "АЗС · жду остановки у подтверждённой канистры"
                return None
        choice = dialog_choice(stage, dialog, self.config.get("food_max_cost", 100))
        if choice is None:
            self.status = "Открыт другой диалог, проверьте «Диалоги»"
            return None
        key = "dialog"
        label = "Ответ в меню «" + str(dialog.get("dialog_title", ""))[:40] + "»"
        if stage == "kiosk":
            if clean(dialog.get("dialog_title")) == "еда и голод":
                key = "food_hint"
            else:
                key, label = "food_buy", "Выбор еды"
        elif stage == "repair_buy":
            now = time.monotonic()
            if now < fresh.shown_at + REPAIR_BUY_DELAY:
                self.status = ("24/7 · выбираю ремонтный набор" if now < fresh.shown_at + REPAIR_SELECT_DELAY
                               else f"24/7 · выбран ремонтный набор, строка {choice['l'] + 1}")
                return None
            if not at_cashier(api) or api.getbottargetposition() is not None:
                self.status = "24/7 · жду остановки у кассы"
                return None
            label = "24/7 · покупка ремонтного набора"
        elif "награду за прохождение этапа обучения" in clean(dialog.get("dialog_info")):
            key = "intermediate_reward"
        if (key in self.sent or api.GetDialog() != dialog or not current()
                or self.fresh_dialog is not fresh or (stage != "kiosk" and self.disconnected)):
            return None
        if stage == "repair_buy" and (api.GetDialog() != dialog or not at_cashier(api)
                                      or api.getbottargetposition() is not None):
            return None

        def respond():
            if stage == "repair_buy":
                self.repair_before = None
                if before_repair_buy is not None:
                    before_repair_buy()
            result = api.SendDialogResponse(**choice)
            if result is not False:
                self.answered_dialog = dict(dialog)
                if stage == "parking" and key == "dialog":
                    self.parking_called = True
            return result
        return self._once(key, respond, label, dialog_hint=(key == "food_hint"))

    def _shop_position(self, api, target, radius):
        if "shop_position" in self.sent:
            return standing_at(api, target, radius, inside=True)
        if not sync_standing(api, target, radius, inside=True):
            self.status = "24/7 · жду остановки и синхронизации в магазине"
            return False
        self.sent.add("shop_position")
        self.status = "24/7 · координаты отправлены, жду ответ игры"
        return True

    def tick_shop_exit(self, api, stage, *, current=lambda: True):
        """The path ends at the streamed door. Never re-use its ID after a reload."""
        if self.disconnected or stage not in SHOP_EXITS or api.getbotinterior() != 1:
            return None
        self.enter(stage)
        now = time.monotonic()
        limit = 2 if stage == "exit_shop" else 1
        if self.exit_attempts >= limit or now < self.exit_next:
            if self.exit_attempts >= limit and now >= self.exit_next:
                self.status = f"24/7 · выход не подтверждён · попыток {self.exit_attempts}"
            return None
        match = shop_object(api, leaving=True)
        target = match[1] if match else SHOP_EXIT
        if not self._shop_position(api, target, 0.9):
            return None
        # Sync may cause an interior transfer or replace the pickup.
        if (not match or shop_object(api, leaving=True) != match
                or not standing_at(api, target, 0.9, inside=True) or self.pending_dialog(api.GetDialog())
                or api.getbotinterior() != 1 or not current()):
            self.status = "24/7 · жду единственную активную точку выхода"
            return None
        self.exit_attempts += 1
        self.exit_next = now + EXIT_RETRY_DELAY
        return self._once("exit_" + str(self.exit_attempts), lambda: api.SendPickup(match[0]),
                          f"Выход из 24/7 · ID {match[0]} · попытка {self.exit_attempts}/{limit}")

    def _open_repair_list(self, api, current):
        if not current() or not standing_at(api, MEDKIT_COUNTER, 6, inside=True):
            return None
        counter = repair_counter(api)
        if counter is None:
            self.status = "24/7 · жду однозначную точку кассы"
            return None
        pickup, target = counter
        pos = api.getbotposition()
        if not valid_point(pos):
            return None
        if math.dist(pos, MEDKIT_COUNTER) > COUNTER_REACH or math.dist(pos, target) > COUNTER_REACH:
            if self.repair_requests or self.pending_dialog(api.GetDialog()) or not current():
                return None
            return self._once("counter", lambda: api.MoveToCoord(
                *target, mode="walk", randomization=0, stop_on_dialog=True, completion_distance=0.4),
                "Подход к кассе второго 24/7")
        if not sync_standing(api, target, COUNTER_REACH, inside=True):
            self.status = "24/7 · жду остановки и синхронизации у кассы"
            return None
        # Sync may replace the pickup, open a menu or advance the quest.
        if (not current() or self.disconnected or self.stage != "repair_buy" or "dialog" in self.sent
                or api.getbotinterior() != 1 or not standing_at(api, MEDKIT_COUNTER, COUNTER_REACH, inside=True)
                or not standing_at(api, target, COUNTER_REACH, inside=True)
                or repair_counter(api) != counter):
            return None
        before = api.GetDialog()
        if self.fresh_dialog or self.pending_dialog(before):
            return None
        # Try the current pickup first. On a missed reply, use the same
        # interaction buttons as manual control, never a cached pickup ID.
        if pickup is not None and ("pickup", pickup) not in self.repair_requests:
            method, key = "pickup", pickup
            label = f"пикап кассы ID {key}"
        elif pickup is not None and ("interact", pickup) not in self.repair_requests:
            method, key = "interact", pickup
            label = f"взаимодействие с кассой ID {key}"
        else:
            method, key = "interact", CONTEXT_INTERACTION
            label = "кнопка взаимодействия у кассы"
        self.repair_requests.append((method, key))
        attempt = len(self.repair_requests)
        self.repair_retry_at = time.monotonic() + REPAIR_LIST_TIMEOUT
        # A reply (including a close) may arrive before the send returns.
        self.repair_before = dict(before) if isinstance(before, dict) else {}
        try:
            sent = api.SendPickup(key) if method == "pickup" else api.pickup_interact(key)
        except Exception as exc:
            self.repair_before = None
            result = "ошибка " + type(exc).__name__
        else:
            result = "запрос отклонён" if sent is False else "жду список товаров"
            if sent is False:
                self.repair_before = None
            elif attempt == 1 and not self.fresh_dialog:
                self.repair_step_at = time.monotonic() + 1.14
        self.status = f"24/7 · {label} · попытка {attempt}/{REPAIR_OPEN_LIMIT} · {result}"
        return self.status

    def tick_shop(self, api, stage, labels, position, ready, *, icons=None, current=lambda: True):
        if self.disconnected or stage not in BUY_TASKS or not ready or not valid_point(position):
            return None
        self.enter(stage)
        if ("dialog" in self.sent or api.getbottargetposition() is not None
                or api.getbotinterior() != 1 or api.getbotsyncstate() != "onfoot"
                or self.pending_dialog(api.GetDialog())):
            return None
        fresh = self.fresh_dialog
        if stage == "repair_buy" and fresh:
            # The callback arrived but the menu disappeared before selection.
            # Give the live snapshot time to catch up before reopening.
            if (time.monotonic() < fresh.shown_at + REPAIR_LIST_TIMEOUT
                    or self.pending_dialog(api.GetDialog()) or self.fresh_dialog is not fresh):
                return None
            self.shop_dialog_closed()
        if stage == "repair_buy" and self.repair_requests:
            now = time.monotonic()
            # A small step at 496.764, only if the list has not opened yet.
            if self.repair_step_at is not None and now >= self.repair_step_at:
                self.repair_step_at = None
                here = routes()["repair_buy.walk"]["points"][-1]
                target = routes()["exit_second_shop.walk"]["points"][0]
                if (standing_at(api, here, 0.18, inside=True) and current()
                        and not self.fresh_dialog and not self.pending_dialog(api.GetDialog())):
                    return self._once("cashier_step", lambda: api.MoveToCoord(
                        *target, mode="walk", stop_on_dialog=True, randomization=0, coord_delay=0.2,
                        accel_time=0, brake_time=0, completion_distance=0.05), "Шаг к кассе 24/7")
            if now < self.repair_retry_at:
                return None
            if len(self.repair_requests) >= REPAIR_OPEN_LIMIT:
                status = f"24/7 · список не открылся после {len(self.repair_requests)} попыток · проверьте «Интерфейсы»"
                if self.status != status:
                    self.status = status
                    return status
                return None
            if not at_cashier(api):
                return None
        if stage == "repair_buy":
            return self._open_repair_list(api, current)
        if "buy_command" in self.sent or (self.fresh_dialog and self.fresh_dialog.stage == stage):
            return None
        # Only the medkit visit uses /buy.
        if math.dist(position, MEDKIT_COUNTER) <= 6:
            target, radius, completion = cashier_marker(icons), 2.0, 1.0
        else:
            counters = [l["position"] for l in labels if isinstance(l, dict)
                        and clean(l.get("text")) in ("список товаров введите /buy", "список товаров введите: /buy")
                        and valid_point(l.get("position")) and math.dist(position, l["position"]) <= 15]
            if len(counters) != 1:
                self.status = "24/7 · ищу надпись «Список товаров» с /buy"
                return None
            x, y, z = counters[0]
            if abs(position[2] - z) > 3:
                return None
            target, radius, completion = (x, y, position[2]), 1.5, 0.6
        if math.dist(position, target) > radius:
            if not current():
                return None
            return self._once("counter", lambda: api.MoveToCoord(*target, mode="walk",
                              randomization=0, stop_on_dialog=True, completion_distance=completion),
                              "Подход к прилавку 24/7")
        if (self._shop_position(api, target, radius) and not self.pending_dialog(api.GetDialog())
                and not (self.fresh_dialog and self.fresh_dialog.stage == stage)
                and api.getbotinterior() == 1 and not self.disconnected and current()):
            return self._once("buy_command", lambda: api.sendchat("/buy"), "Открытие магазина 24/7")

    def tick_inventory(self, api, stage, items, inventory_open, *, current=None, received_at=None):
        if self.disconnected or stage not in ITEM_TASKS:
            self.cancel_medkit_press()
            return None
        self.enter(stage)
        config_key, name = ITEM_TASKS[stage]
        key = "use_" + config_key
        if key in self.sent:
            if stage == "medkit_use" and self.medkit is not None:
                self.status = self.medkit.describe()
            return None
        if not inventory_open:
            self.cancel_medkit_press()
            if "inventory_open" in self.sent:
                if (self.inventory_requested_at is not None
                        and time.monotonic() - self.inventory_requested_at >= INVENTORY_WAIT):
                    self.status = "Инвентарь · нет свежего списка предметов, повтор отключён"
                return None
            if current and not current():
                return None

            def open_once():
                result = api.open_inventory()
                if result is not False:
                    self.inventory_requested_at = time.monotonic()
                return result
            return self._once("inventory_open", open_once, "Открытие инвентаря")
        if items is None:
            self.cancel_medkit_press()
            self.status = "Инвентарь · жду актуальный список своих предметов"
            return None
        config = self.config.get(config_key)
        match = named_inventory_item(items, name, config)
        if match is None:
            self.cancel_medkit_press()
            self.status = "Нет однозначной записи предмета · " + name
            return None
        item_id, slot = match
        medkit = stage == "medkit_use"
        if medkit:
            if current and not current():
                self.cancel_medkit_press()
                return None
            press = self.medkit_press
            if press is None or press.items is not items or press.match != match:
                self.medkit_press = MedkitPress(items, match, received_at)
                self.status = self.medkit_press.status
                return self.status
            if time.monotonic() < press.due:
                return None
        before = read_health(api) if medkit else None
        # Reads can dispatch callbacks, including inventory moves and closes.
        if ((current and not current()) or self.disconnected or self.stage != stage
                or (medkit and (self.medkit_press is not press
                                or named_inventory_item(items, name, config) != match))):
            self.cancel_medkit_press()
            return None
        self.medkit_press = None

        def use_once():
            if not medkit:
                return api.inventory_action(item_id, USE_ITEM, position=slot)
            result = press.send(api)
            if result is not False:
                self.medkit = MedkitUse(slot, before)
            return result
        return self._once(key, use_once, f"Использование · {name}, слот {slot}")

    def tick_food(self, api, stage, menu):
        if self.disconnected or stage != "kiosk" or not isinstance(menu, list):
            return None
        self.enter(stage)
        choice = food_choice(menu, self.config.get("food_max_cost", 100))
        if choice is None:
            self.status = "Киоск · нет подходящей еды с ID и ценой в пределах лимита"
            return None
        price, item_id, name = choice
        return self._once("food_buy", lambda: self.send_food(api, item_id),
                          f"Киоск · {name}, {price} ₽")

    def send_food(self, api, item_id):
        if self.trace_food_request is not None:
            self.trace_food_request(item_id)
        return api.setbotfood(item_id)

    def tick_kiosk(self, api, run, icons, labels, checkpoint, ready, blocked=False, current=None, draws=None):
        if self.disconnected:
            return None
        self.enter("kiosk")
        before = self.status
        generation = run.generation
        now = time.monotonic()
        dialog = api.GetDialog()
        pending_dialog = self.pending_dialog(dialog)
        hint = run.food_hint
        notice_at = run.food_notice_at
        close_key = "kiosk_guide_reopened" if run.guide_reopened else "kiosk_guide_close"
        guide_pending = run.guide_open and close_key not in self.sent
        food_guide = run.guide_id in (FOOD_GUIDE_ID, str(FOOD_GUIDE_ID))
        button = None
        if (not blocked and not pending_dialog and not run.open and not run.closed
                and not hint and notice_at is None and "food_buy" not in self.sent
                and "food_hint_draw" not in self.sent and not run.guide_close_confirmed
                and (not run.guide_open or food_guide)):
            initial = run.before_guide if run.guide_open and food_guide and run.guide_position else None
            button = hint_button(api, draws, before_guide=initial)
        if (blocked or pending_dialog or run.open or run.closed or hint or guide_pending or button is not None
                or notice_at is not None or "food_buy" in self.sent):
            run.stop(api)
        if generation != run.generation or (current and not current()):
            return None
        if "food_buy" in self.sent:
            if run.buy_at is not None and now - run.buy_at >= 10 and "запрос отправлен" in self.status:
                self.status = "Киоск · задание не сменилось, повтор покупки отключён"
        elif blocked:
            self.status = "Киоск · жду завершения диалога NPC"
        elif pending_dialog:
            self.tick_dialog(api, "kiosk", dialog)
        elif run.open or (not run.closed and notice_at is not None):
            if run.rows is not None:
                self.tick_food(api, "kiosk", run.rows)
            elif now - (run.opened_at if run.open else notice_at) < 3:
                self.status = ("Киоск · меню открыто, жду список блюд" if run.open else
                               "Киоск · игра предложила выбрать еду, жду список")
            else:
                item_id = self.config.get("food_client_choice")
                # The menu may be client-side. Require its open signal or the
                # specific in-game signal to select food after interaction.
                cap = self.config.get("food_max_cost", 100)
                ready_for_choice = run.plain or notice_at is not None
                if (ready_for_choice and not run.unsafe and type(item_id) is int and item_id > 0
                        and (cap is None or (type(cap) is int and cap >= 580))):
                    self._once("food_buy", lambda: self.send_food(api, item_id),
                               f"Киоск · выбор ID {item_id}, цена не передана")
                else:
                    self.status = "Киоск · список блюд не распознан, см. «Интерфейсы»"
        elif run.closed:
            self.status = "Киоск · меню закрыто до выбора еды"
        elif hint and hint == run.food_hint and "food_hint" not in self.sent:
            hint_type, hint_id, button = hint
            self._once("food_hint", lambda: api.send_notification_response(
                notification_type=hint_type, notification_s=hint_id, button=button),
                "Киоск · подсказка «Еда и голод»")
        elif button is not None:
            self._once("food_hint_draw", lambda: api.sendClickTextdraw(button),
                       "Киоск · нижняя кнопка «Еда и голод»")
            run.next_try = now + GUIDE_MENU_WAIT
        elif guide_pending:
            if "food_hint_draw" in self.sent and now < run.next_try:
                self.status = "Киоск · жду меню после нижней кнопки"
            else:
                self._once(close_key, lambda: run.dismiss_guide(api, now),
                           f"Киоск · закрытие подсказки {KIOSK_GUIDE_INTERFACE}, ID {run.guide_id}")
        elif food_guide and (run.guide_close_sent or run.guide_close_confirmed):
            due = None
            if (ready and getattr(run, "version", None) == self.kiosk_version
                    and self.config.get("food_max_cost", 100) is None
                    and self.config.get("food_client_choice") == 8):
                due = run.client_order_at(api, now, current, self.kiosk_delivered)
            if generation != run.generation or (current and not current()):
                return None
            retry = run.retry_menu(api, now, current) if ready and due is None else None
            if due is not None and now < due:
                self.status = "Киоск · точка исчезла, доставка подтверждена, жду список блюд"
            elif due is not None:
                self._once("food_buy", lambda: self.send_food(api, 8),
                           "Киоск · точка исчезла, пробую блюдо ID 8 без списка")
            elif retry:
                self.status = retry
            elif run.menu_retried and not run.retry_accepted:
                self.status = "Киоск · движок не принял повторное нажатие"
            elif run.menu_retried and not ready:
                self.status = "Киоск · после повтора управление заблокировано"
            elif run.menu_retried:
                self.status = ("Киоск · жду меню после повторного нажатия" if now < run.next_try else
                               "Киоск · после повторного нажатия меню не пришло, покупка не отправлена")
            elif now < run.next_try:
                self.status = "Киоск · жду меню после подсказки"
            elif run.menu_packets != run.packets_before_guide:
                self.status = "Киоск · пакет меню получен, жду распознавания"
            elif not ready:
                self.status = "Киоск · жду разблокировки управления для повторного нажатия"
            elif not run.guide_position:
                self.status = "Киоск · после подсказки меню ещё не пришло, место нажатия 18 не подтверждено"
            elif run.unsafe:
                self.status = "Киоск · валюта не подтверждена, покупка отключена"
            elif run.food_hint:
                self.status = "Киоск · остаётся открытым уведомление о еде"
            else:
                self.status = "Киоск · повтор недоступен, жду меню"
        elif food_guide and run.guide_open:
            self.status = "Киоск · движок не отправил закрытие подсказки"
        elif self.sent & {"food_hint", "food_hint_draw"} and now < run.next_try:
            self.status = "Киоск · жду меню после подсказки"
        else:
            self.status = run.approach(api, icons, labels, checkpoint, ready, now, draws=draws)
        if self.sent & {"food_hint", "food_hint_draw"} and run.hint_at is None:
            run.hint_at = now
            run.next_try = max(run.next_try, now + 3)
        if "food_buy" in self.sent and run.buy_at is None:
            run.buy_at = now
        run.status = self.status
        return self.status if before != self.status else None

    def tick_styling(self, api, stage, menu, ready):
        """Apply the free black preset shown in the tutorial."""
        if self.disconnected or stage != "drive_style" or not ready:
            return None
        self.enter(stage)
        if not isinstance(menu, dict) or menu.get("open") is not True:
            return None
        if menu.get("currency") != "RUB_GAME" or clean(menu.get("title")) not in ("стайлинг центр", "стайлинг-центр"):
            self.status = "Стайлинг: неподтверждённое меню"
            return None
        colors = menu.get("colors")
        if not isinstance(colors, list):
            self.status = "Стайлинг · жду список готовых цветов"
            return None
        matches = [c for c in colors if isinstance(c, dict)
                   and c.get("rgb") == [0, 0, 0]
                   and type(c.get("id")) is int and c["id"] >= 0
                   and type(c.get("price")) is int and c["price"] == 0]
        if len(matches) != 1:
            self.status = "Стайлинг: нет однозначного бесплатного чёрного цвета"
            return None
        color_id = matches[0]["id"]
        select = getattr(api, "select_story_color", None)
        buy = getattr(api, "buy_story_color", None)
        if not callable(select) or not callable(buy):
            self.status = "Стайлинг: отсутствует проверенный адаптер"
            return None
        if "style_buy" in self.sent:
            return None
        if type(menu.get("selected_id")) is not int or menu["selected_id"] != color_id:
            if isinstance(api, MenuControls) and not api.ready("color", color_id):
                self.status = "Стайлинг · нет доступной кнопки чёрного цвета"
                return None
            return self._once("style_select", lambda: select(color_id), "Выбор чёрного цвета")
        if type(menu.get("total")) is not int or menu["total"] != 0:
            self.status = "Стайлинг: стоимость не равна 0"
            return None
        if isinstance(api, MenuControls) and not api.ready("buy", color_id):
            self.status = "Стайлинг · нет доступной кнопки «Купить»"
            return None
        return self._once("style_buy", lambda: buy(color_id, 0), "Покупка чёрного цвета")

    def tick_pump(self, api, station, current):
        """Allow the automatic dialog first, then request the same pickup once."""
        if (self.disconnected or self.stage != "canister" or not station.can_buy
                or "dialog" in self.sent or "pump" in self.sent):
            return None
        match = canister_pickup(api)
        if not match or not standing_at(api, match[1], 0.5, inside=False) or not current():
            self.pump_contact = None
            self.status = "АЗС · жду точку покупки канистры у колонки"
            return None
        if not self.pump_contact or self.pump_contact[0] != match:
            self.pump_contact = None
            if sync_standing(api, match[1], 0.5, inside=False):
                self.pump_contact = (match, time.monotonic())
                self.status = "АЗС · у канистры, жду окно покупки"
            return None
        if (time.monotonic() - self.pump_contact[1] < PUMP_SETTLE or self.pending_dialog(api.GetDialog())
                or canister_pickup(api) != match or not current()):
            return None
        return self._once("pump", lambda: api.SendPickup(match[0]), f"АЗС · канистра у колонки {match[0]}")

    def tick_station_offer(self, api, station, current):
        offer = station.offer
        if self.disconnected or self.stage != "refuel" or self.fuel_requested or not offer:
            return None
        opened, liters, total = offer
        money = api.getbotmoney()
        limit = self.config.get("fuel_max_cost", 5000)
        if (type(money) not in (int, float) or not math.isfinite(money) or type(limit) is not int
                or limit <= 0 or not 0 <= total <= min(money, limit)):
            self.status = "АЗС · недостаточно игровых рублей или превышен лимит"
            return None
        if (api.getbotinterior() != 0 or api.getbotsyncstate() != "vehicle"
                or not near(api.getbotposition(), STATION, 6)
                or api.getbottargetposition() is not None or not current() or station.offer is not offer
                or not 0 <= time.monotonic() - opened <= 10):
            self.status = "АЗС · жду актуальное предложение у колонки"
            return None
        self.fuel_requested = True
        return self._once("fuel_pay", lambda: api.session.send_json(
            2, {"f": 1, "t": 0, "v": liters}, packet_name="interface_tutorial_fuel"),
            f"АЗС · АИ-95, {liters} л за {total} игровых рублей")

    def tick_fuel(self, api, stage, menu, ready):
        """Refueling requires a verified live adapter; no raw guessed packets."""
        if self.disconnected or stage != "refuel" or not ready:
            return None
        self.enter(stage)
        if self.fuel_requested:
            return None
        quote = fuel_quote(menu, self.config.get("fuel_max_cost", 5000))
        pay = getattr(api, "pay_story_fuel", None)
        if not callable(pay) or not isinstance(menu, dict) or menu.get("open", True) is not True:
            self.status = "АЗС · жду меню с кнопкой оплаты"
            return None
        if quote is None:
            if (isinstance(api, MenuControls) and type(menu.get("liters")) is int and menu["liters"] == 0
                    and menu.get("recommended") == menu.get("selected")
                    and menu.get("total") in (None, 0) and api.ready("fill", None)):
                liters = menu.get("full_liters")
                price = menu.get("unit_price")
                if type(liters) is int and type(price) is int:
                    estimate = dict(menu, liters=liters, total=liters * price)
                    if fuel_quote(estimate, self.config.get("fuel_max_cost", 5000)):
                        # This only sets the quantity. Payment requires a fresh, matching server quote.
                        return self._once("fuel_fill", api.fill_story_tank, "Выбор полного бака")
            self.status = ("АЗС · жду доступный объём топлива" if menu.get("liters") == 0 else
                           "АЗС · нет подтверждённых литров и суммы в пределах лимита")
            return None
        grade, liters, total = quote
        # A newer adapter exposes the actual current selection separately.
        # Wait for the refreshed quote before paying, rather than assuming a click succeeded.
        if "selected" in menu and menu["selected"] != grade:
            select = getattr(api, "select_story_fuel", None)
            if not callable(select):
                self.status = "АЗС: нет адаптера выбора рекомендованного топлива"
                return None
            if isinstance(api, MenuControls) and not api.ready("grade", grade):
                self.status = "АЗС · нет доступной кнопки для " + grade
                return None
            return self._once("fuel_select", lambda: select(grade),
                              "Выбор рекомендованного топлива " + grade)
        if isinstance(api, MenuControls) and (menu.get("selected") != grade or not api.ready("pay", grade)):
            self.status = "АЗС · жду выбранное топливо и кнопку «Оплатить»"
            return None
        self.fuel_requested = True
        return self._once("fuel_pay", lambda: pay(grade,liters,total),
                          "Заправка "+grade+", "+str(liters)+" л")

    def tick_gift_button(self, api, stage, draws):
        if self.disconnected or stage != "gift":
            return None
        self.enter(stage)
        if self.sent.intersection({"daily_free", "case_open", "take_reward", "gift_button"}):
            return None
        # The last quest specifically requests the live "Получить" control.
        matches = [key for key, (label, enabled) in draws.items() if enabled and clean(label) == "получить"]
        if len(matches) != 1:
            return None
        key = matches[0]
        live = api.gettextdraw(key)
        if not isinstance(live, dict) or not live.get("selectable") or clean(live.get("text")) != "получить":
            return None
        if any(live.get(flag) for flag in ("price", "paid", "premium", "donate", "disabled")):
            return None
        return self._once("gift_button", lambda: api.sendClickTextdraw(key), "Получение учебного подарка")

    def tick_free_gift(self, api, stage, seconds):
        if self.disconnected or stage != "gift" or type(seconds) is not int:
            return None
        self.enter(stage)
        if seconds != 0:
            self.status = "Ежедневный подарок недоступен, жду подтверждения игры"
            return None
        return self._once("daily_free", api.GetFreeReward, "Бесплатный ежедневный подарок")

    def tick_reward(self, api, stage, rewards):
        if self.disconnected or stage != "gift":
            return None
        self.enter(stage)
        matches = [r["id"] for r in rewards if isinstance(r, dict) and tutorial_case(r.get("name"))
                   and type(r.get("id")) is int and r["id"] > 0]
        if len(matches) != 1 or api.get_rewards() != rewards:
            self.status = "Подарок · жду подтверждённый учебный кейс"
            return None
        return self._once("take_reward", lambda: api.take_reward(reward_id=matches[0]),
                          "Получение учебного кейса")

    def tick_case(self, api, stage, available_cases, prize_ids):
        if self.disconnected or stage!="gift":
            return None
        self.enter(stage)
        # ID must match the specific tutorial gift and be present in owned cases.
        case_id=self.config.get("tutorial_case_id")
        if self.case_requested:
            if (not self.case_collected and isinstance(prize_ids,list) and prize_ids
                and all(type(p) is int and p>0 for p in prize_ids)):
                self.case_collected=True
                return self._once("case_collect",lambda:api.CaseCollectReward(prize_ids),
                                  "Получение награды кейса")
            return None
        if case_id is None:
            named = [c.get("case_id") for c in available_cases if isinstance(c, dict)
                     and tutorial_case(c.get("name"))]
            case_id = named[0] if len(named) == 1 else None
        if type(case_id) is not int or case_id <= 0:
            self.status = "Кейсы · нет ID учебного кейса с подтверждённым названием"
            return None
        matches=[c for c in available_cases if isinstance(c,dict)
                 and type(c.get("case_id")) is int and c["case_id"] == case_id
                 and not c.get("paid") and c.get("price", 0) == 0
                 and type(c.get("count")) is int and c["count"]>0]
        if len(matches)!=1:
            self.status="Учебный кейс отсутствует среди принадлежащих игроку кейсов"
            return None
        if prize_ids:
            self.status="Уже открыт экран награды; автоматическое открытие запрещено"
            return None
        self.case_requested=True
        return self._once("case_open",lambda:api.CaseOpen(case_id,skip_animation=False),
                          "Открытие принадлежащего игроку кейса")

    def tick_mine(self, api, stage, labels, position, ready, checkpoint=None, *, at_dig_site=False):
        """Continue the mining portion only after the actual hiring dialog.
        A server task transition, never a timer, authorizes delivery.
        """
        if self.disconnected or stage != "uniform" or "dialog" not in self.sent_by_stage.get("uniform", set()):
            return None
        get_state = getattr(api, "get_story_mine_state", None)
        state = get_state() if callable(get_state) else None
        if isinstance(state, dict) and state.get("phase") in ("digging", "timing", "success", "failed"):
            if api.getbottargetposition() is not None:
                api.StopMoveToCoord()
                return None
            note = self.mine.tick(api, stage, state)
            self.status = self.mine.status
            if (isinstance(api, MenuControls) and state.get("phase") == "timing"
                    and not isinstance(state.get("press"), dict)):
                self.status = "Раскопка руды · кнопка не передана движку"
            return note
        if not ready or api.getbottargetposition() is not None or not valid_point(position):
            return None
        if at_dig_site:
            self.status = "Шахта · на месте добычи, жду прогресс или задание сдать руду"
            return None
        matches = [l["position"] for l in labels if isinstance(l,dict)
                 and clean(l.get("text"))=="место добычи руды" and valid_point(l.get("position"))
                 and math.dist(position,l["position"])<=25 and abs(position[2]-l["position"][2])<=3]
        if isinstance(checkpoint, (tuple, list)):
            checkpoint = checkpoint[:3]
        if len(matches) > 1 and valid_point(checkpoint):
            matches = [p for p in matches if math.dist(p, checkpoint) <= 2]
        if len(matches) != 1:
            self.status = "Шахта: ожидание однозначной метки добычи"
            return None
        point = matches[0]
        if math.dist(position, point) <= 0.8:
            self.status = ("Шахта: ожидание интерфейса добычи" if callable(get_state)
                           else "Шахта: нет адаптера живого состояния мини-игры")
            return None
        return self._once("mine_approach", lambda: api.MoveToCoord(*point, mode="walk",
                          stop_on_dialog=True, completion_distance=0.5), "Подход к месту добычи")
