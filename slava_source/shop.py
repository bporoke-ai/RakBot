"""One 24/7 visit. Only the current list can authorize a purchase."""
import math
import re

from game_interaction import CONTEXT_INTERACTION
from story_actions import SHOP_TITLE, active_dialog, clean, dialog_choice
from story_shop import (COUNTER_REACH, MEDKIT_COUNTER, REPAIR_LIST_TIMEOUT,
                        REPAIR_OPEN_LIMIT, at_cashier, repair_counter)


def selection(stage, dialog):
    if not active_dialog(dialog) or clean(dialog.get("dialog_title")) != SHOP_TITLE:
        return None
    # The relay can omit button text and show only a numbered item. Otherwise
    # derive the zero-based row from the actual list, skipping a tablist header.
    fields = dict(dialog)
    if not fields.get("dialog_button1"):
        fields["dialog_button1"] = "Купить"
    choice = dialog_choice("medkit_buy" if stage == 8 else "repair_buy", fields)
    if not choice:
        return None
    rows = fields["dialog_info"].replace("\r\n", "\n").rstrip("\n").split("\n")
    if fields["dialog_style"] == 5:
        rows = rows[1:]
    index = choice["l"]
    text = re.sub(r"\{[0-9a-fA-F]{6,8}\}", "", rows[index].split("\t", 1)[0]).strip()
    if len(rows) == 1 and not dialog.get("dialog_button1") and fields["dialog_style"] == 2:
        if clean(text) == ("2. аптечка" if stage == 8 else "6. ремонтный набор"):
            index = 1 if stage == 8 else 5
    return {"r": 1, "l": index, "i": text}


def request_label(method):
    if method == "/buy":
        return method
    if method is None:
        return "кнопка взаимодействия"
    return f"пикап ID {method}"


class Counter:
    def __init__(self):
        self.dialog = self.choice = None
        self.due = self.next_request = 0.0
        self.requests = []
        self.sent = False

    def show(self, stage, dialog, now):
        if self.sent or self.dialog == dialog:
            return
        self.dialog = dialog if active_dialog(dialog) else None
        self.choice = selection(stage, self.dialog)
        self.due = now + 1.42

    def respond(self, api, now):
        if self.sent:
            return "24/7 · выбор отправлен, жду смены задания"
        if not at_cashier(api):
            return None
        if not self.dialog:
            return None
        if not self.choice:
            return "24/7 · проверьте список товаров и цену в разделе «Интерфейсы»"
        label = self.choice["i"]
        if now < self.due:
            return f"24/7 · выбран товар «{label}»"
        live = api.GetDialog()
        if live is not None and any(live.get(k) != self.dialog.get(k) for k in (
                "dialog_id", "dialog_style", "dialog_title", "dialog_info",
                "dialog_button1", "dialog_button2")):
            return "24/7 · окно изменилось, жду актуальный список"
        if not api.session.connected:
            return "24/7 · нет соединения"
        if api.SendDialogResponse(**self.choice) is False:
            self.next_request = now + REPAIR_LIST_TIMEOUT
            self.dialog = self.choice = None
            return "24/7 · движок не принял выбор товара"
        self.sent = True
        return f"24/7 · выбран товар «{label}», жду ответа игры"

    def request(self, api, stage, now, log):
        if (self.dialog or self.sent or not api.session.connected
                or not at_cashier(api) or api.getbottargetposition() is not None):
            return None
        if now < self.next_request:
            return f"24/7 · жду список товаров · {request_label(self.requests[-1])}"
        if len(self.requests) >= REPAIR_OPEN_LIMIT:
            return "24/7 · список не открылся · " + " → ".join(map(request_label, self.requests))
        pos = api.getbotposition()
        if math.dist(pos, MEDKIT_COUNTER) > COUNTER_REACH:
            return "24/7 · касса вне радиуса взаимодействия"

        # The second store advertises /buy at the counter. Opening the list
        # does not require a streamed pickup or authorize a purchase.
        if stage == 18 and not self.requests:
            method = "/buy"
        else:
            counter = repair_counter(api)
            if counter is None:
                return "24/7 · жду однозначную точку кассы"
            pickup, target = counter
            if math.dist(pos, target) > COUNTER_REACH:
                return "24/7 · касса вне радиуса взаимодействия"
            if pickup is not None and pickup not in self.requests:
                method = pickup
            elif stage == 8 and "/buy" not in self.requests:
                method = "/buy"
            else:
                method = None

        if method == "/buy":
            api.sendchat("/buy")
        elif method is None:
            api.pickup_interact(CONTEXT_INTERACTION)
        else:
            api.SendPickup(method)
        self.requests.append(method)
        self.next_request = now + REPAIR_LIST_TIMEOUT
        status = f"24/7 · запрос списка {len(self.requests)}/{REPAIR_OPEN_LIMIT} · {request_label(method)}"
        log(status)
        return status
