"""The NGRSK promotion for one connected RakBot player."""
from collections import deque
import json
from pathlib import Path
import re
import time

from autopumping.cbt2_setup import parse_reward_entries

CODE = "NGRSK"
CASE_ID = 43
CASE_NAME = "КЕЙС: Новогодние Игрушки"
AWARDS = {
    item["id"]: {"name": item["name"], "count": item["count"]}
    for item in json.loads(
        Path(__file__).with_name("assets").joinpath("promo_case_43.json").read_text(encoding="utf-8")
    )
}

# Delay after each inbound UI event (seconds, PCAPdroid 20_02_58).
UI_ACTIONS = {
    "reward_preview": (1.065, "interface_reward_take"),
    "reward_claim": (0.472, "interface_reward_take"),
    # UI 74 t=3 uses RELIABLE (2) in the capture, unlike generic interface_sync.
    "cases": (0.720, "interface_case_open"),
    "case_selected": (2.621, "interface_case_open"),
    "case_result": (2.494, "interface_case_open"),
    "collection": (4.848, "interface_case_collect_reward"),
    "close": (2.644, "interface_case_menu_close"),
}
STEP_TIMEOUT = 15
TRAINING_START_GRACE = 12
POST_TRAINING_SCENE_WINDOW = 3.0
TRAINING_STEPS = ("quest_menu", "quest_exit")
QUEST_END_MESSAGE = "прохождение пролога прекращено"
STEPS = {
    "spawn": "Первый спавн",
    "cinematic": "Пропуск катсцены",
    "quest_ready": "Ожидание начального задания",
    "promo_menu": "Меню /promo",
    "promo_input": "Ввод NGRSK",
    "promo_confirm": "Подтверждение NGRSK",
    "promo_popup": "Закрытие окна активации",
    "quest_menu": "Диалог /stopq",
    "quest_exit": "Ожидание сообщения в чате о завершении пролога",
    "reward_list": "Список /reward",
    "reward_preview": "Выбор кейса в /reward",
    "reward_claim": "Забор кейса",
    "cases": "Меню кейсов",
    "case_selected": "Выбор кейса 43",
    "case_result": "Открытие кейса",
    "collection": "Сбор приза",
    "close": "Закрытие кейсов",
}
COLORS = re.compile(r"\{[0-9A-Fa-f]{6,8}\}")


def plain(value):
    return COLORS.sub("", str(value or "")).strip()


def open_quest_menu(api):
    """Use the quest HUD button, distinct from the /stopq chat command."""
    from samp.constants import RPC
    from samp.packets import PacketBuilder, RPCBuilder

    if not api.session.connected:
        raise ConnectionError("Disconnected")
    payload = bytes.fromhex("0e00000006")
    packet = PacketBuilder.rpc(RPCBuilder.create(RPC.PICKED_UP_INTERACT, payload))
    api.session._sender.send(packet, rpc_name="picked_up_interact")


def dialog_text(dialog, key):
    return " ".join(plain(dialog.get(key)).casefold().split())


def is_tutorial_confirmation(dialog):
    if not isinstance(dialog, dict) or dialog.get("dialog_id") in (None, -1, 65535):
        return False
    title = dialog_text(dialog, "dialog_title").rstrip("?! ")
    accept = dialog_text(dialog, "dialog_button1")
    decline = dialog_text(dialog, "dialog_button2")
    return (
        title.split("|")[-1].strip() in ("прекратить обучение", "прекратить прохождение обучения")
        and accept in ("да", "прекратить", "прекратить обучение")
        and decline in ("", "нет", "вернуться в обучение", "отмена")
    )


class PromoRun:
    def __init__(self):
        self.events = deque(maxlen=32)
        self.snapshot = None
        self.step = None
        self.deadline = 0.0
        self.dialog_stamp = None
        self.reward_id = None
        self.prizes = []
        self.collected = False
        self.quest_closed = False
        self.quest_health_restored = False
        self.quest_spawn_at = None
        self.quest_chat_at = None
        self.quest_spawn_acknowledged = False
        self.cinematic_pending = False
        self.cinematic_closed_at = 0.0
        self.promo_gift_open = False
        self.promo_gift_closed = False
        self.reward_ready_at = 0.0

    @property
    def active(self):
        return self.step is not None

    def start(self, run_id):
        if self.active:
            return False
        self.pending_ui = None
        self.reward_closed = False
        self.promo_attempts = 0
        self.promo_rpc_seen = False
        self.promo_dialog = None
        self.quest_button_sent = False
        self.stopq_retry_at = 0
        self.unexpected_dialog = None
        self.events.clear()
        self.dialog_stamp = None
        self.reward_id = None
        self.prizes = []
        self.collected = False
        self.quest_closed = False
        self.quest_health_restored = False
        self.quest_spawn_at = None
        self.quest_chat_at = None
        self.quest_spawn_acknowledged = False
        self.promo_gift_open = False
        self.promo_gift_closed = False
        self.reward_ready_at = 0.0
        self.snapshot = {"run_id": run_id}
        self._advance("spawn")
        return True

    def on_cinematic_started(self):
        self.cinematic_pending = True

    def on_cinematic_skipped(self):
        if self.cinematic_pending:
            self.cinematic_closed_at = time.monotonic()
            self.cinematic_pending = False

    def on_ui(self, interface, data):
        if interface == 76 and data.get("c") == 1:
            self.on_cinematic_skipped()
        elif interface == 31 and self.step in ("promo_confirm", "promo_popup"):
            if data.get("c") == 1:
                self.promo_gift_open = False
            elif data.get("o") == 1 and "спасибо за активацию" in plain(data.get("m")).casefold():
                self.promo_gift_open = True
        elif self.active and interface in (73, 74, 127):
            if interface == 74 and data.get("c") == 1:
                self.reward_closed = True
            self.events.append((self.step, interface, data))
        elif interface == 39:
            self._training_event("quest", data)

    def on_training_health(self, health):
        self._training_event("health", health)

    def on_training_spawn_grant(self, status):
        if status in (1, 2):
            self._training_event("spawn", status)

    def on_server_chat(self, message):
        if self.step in TRAINING_STEPS and plain(message).strip(" |.!").casefold() == QUEST_END_MESSAGE:
            self._training_event("confirmed", None)

    def _training_event(self, event, data):
        if self.step in TRAINING_STEPS:
            self.events.append(("training", event, data))

    def fail(self, reason):
        if self.active:
            if self.collected:
                self._finish("ok", cleanup_error=reason)
            else:
                self._finish("error", error=reason)

    def _publish(self, status, **fields):
        rewards = [{"award_id": value, **AWARDS.get(value, {})} for value in self.prizes]
        self.snapshot = {
            "run_id": self.snapshot["run_id"],
            "status": status,
            "step": self.step,
            "stage": (("Кнопка задания · ожидание меню" if self.quest_button_sent else "Диалог /stopq")
                      if self.step == "quest_menu" else STEPS[self.step]),
            "rewards": rewards,
            "collected": self.collected,
            **fields,
        }

    def _advance(self, step):
        self.step = step
        wait = {
            "spawn": 30, "cinematic": 20, "quest_ready": TRAINING_START_GRACE, "quest_exit": 30,
        }.get(step, STEP_TIMEOUT)
        self.deadline = time.monotonic() + wait
        self._publish("running")

    def _finish(self, status, **fields):
        self._publish(status, **fields)
        self.step = None

    def _schedule(self, step, interface, data):
        delay, packet_name = UI_ACTIONS[step]
        self.pending_ui = (time.monotonic() + delay, step, interface, data, packet_name)

    def _flush_ui(self, api, now):
        due, step, interface, data, packet_name = self.pending_ui
        if now < due:
            return
        self.pending_ui = None
        self._advance(step)
        if step == "cases":
            self.case_command_at = now + 3
            self.case_route = "reward"
            self.donate_seen = False
            self.case_menu_seen = False
        if step == "reward_preview":
            self.claim_after = now + 3
        if not api.session.send_json(interface, data, packet_name=packet_name):
            self.fail("Движок не отправил действие")

    def _reply(self, api, next_step, dialog, index, text):
        self.dialog_stamp = dialog.get("updated_at")
        self._advance(next_step)
        if not api.SendDialogResponse(r=1, l=index, i=text):
            self.fail("Движок не отправил ответ диалогу")

    def tick(self, api, *, spawned, training_active=False):
        if not self.active:
            return
        try:
            self._tick(api, spawned, training_active)
        except Exception as exc:
            self.fail(f"Ошибка движка ({type(exc).__name__})")

    def _tick(self, api, spawned, training_active):
        now = time.monotonic()
        if self.step == "spawn" and spawned:
            self._advance("cinematic" if self.cinematic_pending else "quest_ready")
        elif self.step == "cinematic" and not self.cinematic_pending:
            self._advance("quest_ready")

        if self.step == "quest_ready":
            if self.cinematic_pending:
                self._advance("cinematic")
            elif (training_active or now >= self.deadline) and now >= self.cinematic_closed_at + 1.5:
                self.stopq_retry_at = now + 3.5
                self.dialog_stamp = (api.GetDialog() or {}).get("updated_at")
                self._advance("quest_menu")
                api.sendchat("/stopq")
        elif self.step in (*TRAINING_STEPS, "promo_menu", "promo_input", "promo_confirm"):
            dialog = api.GetDialog() or {}
            if (dialog.get("dialog_id") not in (None, -1, 65535)
                    and dialog.get("updated_at") != self.dialog_stamp):
                self._handle_dialog(api, dialog)
                if self.step == "quest_menu":
                    self.unexpected_dialog = dialog.get("dialog_id")

        while self.active and self.events:
            step, interface, data = self.events.popleft()
            if step == "training" and self.step in TRAINING_STEPS:
                self._handle_training_event(api, interface, data)
            elif step == self.step:
                # A late grant supersedes a queued claim for the same reward.
                if (self.pending_ui and self.pending_ui[1] == "reward_claim"
                        and interface == 74 and data.get("id") == self.reward_id
                        and data.get("t") == 4 and data.get("s") == 1):
                    self.pending_ui = None
                if self.pending_ui is None:
                    self._handle_ui(api, interface, data)

        # A preview ack is optional for the engine's direct reward claim.
        # Drain pending responses first and never repeat the actual claim.
        if self.active and self.pending_ui:
            self._flush_ui(api, now)
        elif self.step == "cases" and self.case_command_at <= now < self.deadline:
            self._navigate_cases(api, now)
        elif self.step == "reward_preview" and self.claim_after <= now < self.deadline:
            self._claim_reward()

        if (self.step == "quest_menu" and self.quest_chat_at is None
                and not self.quest_button_sent and not self.cinematic_pending
                and self.unexpected_dialog is None
                and max(self.stopq_retry_at, self.cinematic_closed_at + 1.5) <= now < self.deadline):
            self.quest_button_sent = True
            self._advance("quest_menu")
            open_quest_menu(api)

        if (self.step == "promo_menu" and self.promo_dialog is None
                and self.promo_attempts < 3 and not self.cinematic_pending
                and max(self.promo_retry_at, self.cinematic_closed_at + 1.5) <= now < self.deadline):
            self._request_promo(api)

        if self.step in TRAINING_STEPS and self.quest_chat_at is not None and not self.cinematic_pending:
            # Minsk's seasonal cinematic can start shortly after the quest-end message.
            ready_at = max(
                self.quest_chat_at + POST_TRAINING_SCENE_WINDOW,
                0 if self.quest_spawn_acknowledged else (self.quest_spawn_at or 0) + 1.0,
                self.cinematic_closed_at + 0.5,
            )
            if time.monotonic() >= ready_at:
                self.dialog_stamp = (api.GetDialog() or {}).get("updated_at")
                self._advance("promo_menu")
                self._request_promo(api)
        elif self.step == "promo_popup":
            self._finish_promo_popup(api)

        if self.active and self.step != "quest_ready" and time.monotonic() >= self.deadline:
            if self.step == "quest_menu":
                if self.quest_chat_at is not None:
                    self.fail("Пролог завершён, ожидание окончания катсцены")
                elif self.unexpected_dialog is not None:
                    self.fail(f"После /stopq не распознан диалог ID {self.unexpected_dialog}")
                else:
                    self.fail("Нет диалога после /stopq и кнопки задания" if self.quest_button_sent else "Нет диалога после /stopq")
            elif self.step == "cases":
                self.fail("Меню кейсов получено без списка бесплатных открытий" if self.case_menu_seen
                          else "Магазин открылся, но список кейсов не получен" if self.donate_seen
                          else "Нет ответа меню кейсов или магазина после /donate")
            elif self.step == "reward_claim":
                self.fail(f"/reward не подтвердил выдачу кейса 43 (ID награды {self.reward_id})")
            elif self.step == "promo_menu":
                if self.promo_dialog:
                    self.fail(f"После /promo получен другой диалог ({self.promo_dialog})")
                elif self.promo_rpc_seen:
                    self.fail(f"Исходящая /promo зафиксирована, диалог не получен. Попыток: {self.promo_attempts}")
                else:
                    self.fail("Движок не зафиксировал исходящую команду /promo")
            elif self.step == "quest_exit":
                self._finish(
                    "error", error="В чате не получено подтверждение завершения пролога",
                    quest_closed=self.quest_closed, health_restored=self.quest_health_restored,
                    spawn_sent=self.quest_spawn_at is not None,
                )
            else:
                self.fail("Сервер не подтвердил действие за отведённое время")

    def _request_promo(self, api):
        self.promo_attempts += 1
        self.promo_retry_at = time.monotonic() + 4
        self._publish("running", stage=f"Меню /promo · попытка {self.promo_attempts}/3")
        api.sendchat("/promo")

    def _finish_promo_popup(self, api):
        if self.cinematic_pending:
            return
        now = time.monotonic()
        if self.promo_gift_open and not self.promo_gift_closed:
            if not api.send_json(31, {"c": 1}):
                self.fail("Не удалось закрыть окно «Спасибо за активацию»")
                return
            self.promo_gift_closed = True
            self.reward_ready_at = max(self.reward_ready_at, now + 0.35)
        if now >= self.reward_ready_at:
            self._advance("reward_list")
            api.sendchat("/reward")

    def _handle_training_event(self, api, event, data):
        if event == "confirmed":
            self.quest_chat_at = time.monotonic()
        elif event == "spawn" and self.quest_spawn_at is None:
            self.quest_spawn_at = time.monotonic()
            api.session.send_rpc_spawn()
        elif event == "health":
            self.quest_health_restored = data == 100
        elif event == "quest":
            if data.get("c") == 1:
                self.quest_closed = True
            elif data.get("t") == 4 and self.quest_spawn_at is not None:
                self.quest_spawn_acknowledged = True

    def _handle_dialog(self, api, dialog):
        title = dialog_text(dialog, "dialog_title")
        info = dialog_text(dialog, "dialog_info")
        style = dialog.get("dialog_style")
        if self.step == "promo_menu":
            self.promo_dialog = f"ID {dialog.get('dialog_id')}, стиль {style}"
        if self.step == "promo_menu" and style in (2, 4, 5):
            row = self._find_row(dialog, "активировать промокод")
            if row:
                self._reply(api, "promo_input", dialog, *row)
        elif (self.step in ("promo_menu", "promo_input") and style == 1
              and "промокод" in title and re.search(r"введите (?:ваш |свой )?промокод", info)):
            self._reply(api, "promo_confirm", dialog, 0, CODE)
        elif self.step == "promo_confirm" and "активация промокода" in title and style == 0:
            if "успешно активировали промокод" not in info or CODE.casefold() not in info:
                self.fail("Сервер не подтвердил активацию NGRSK")
                return
            self.reward_ready_at = time.monotonic() + 0.65
            self._reply(api, "promo_popup", dialog, 0, "")
        elif self.step in TRAINING_STEPS and is_tutorial_confirmation(dialog):
            self._reply(api, "quest_exit", dialog, 0, "")
        elif self.step == "quest_menu" and style in (2, 4, 5):
            row = self._find_row(dialog, "прекратить обучение")
            if not row and ("задани" in title or "обучен" in title or "пролог" in title):
                row = self._find_row(dialog, "прекратить прохождение")
            if row:
                self._reply(api, "quest_exit", dialog, *row)

    @staticmethod
    def _find_row(dialog, fragment):
        rows = str(dialog.get("dialog_info") or "").splitlines()
        if dialog.get("dialog_style") == 5:
            rows = rows[1:]
        for index, row in enumerate(rows):
            label = plain(row.split("\t", 1)[0])
            if fragment in " ".join(label.casefold().split()):
                return index, label
        return None

    def _claim_reward(self):
        self._schedule("reward_claim", 74, {"id": self.reward_id, "s": 1, "t": 4})

    def _handle_ui(self, api, interface, data):
        step = self.step
        if interface == 74 and step == "reward_list" and "pr" in data:
            matches = [
                item["id"] for item in parse_reward_entries(data)
                if item["raw"].get("el") == CASE_ID and item["raw"].get("td") == 4
                and item["raw"].get("st") == 1 and item["id"] > 0
            ]
            if len(matches) != 1:
                self.fail("В /reward нет единственной доступной награды с кейсом 43")
                return
            self.reward_id = matches[0]
            self._schedule("reward_preview", 74, {"id": self.reward_id, "s": 2, "t": 4})
        elif interface == 74 and data.get("t") == 4 and data.get("id") == self.reward_id:
            if step == "reward_preview" and data.get("s") == 2:
                self._claim_reward()
            elif step in ("reward_preview", "reward_claim") and data.get("s") == 1:
                self._schedule("cases", 74, {"t": 3})
        elif interface == 73:
            self._handle_cases(api, data)
        elif interface == 127 and step == "cases":
            if data.get("o") == 1 and not self.donate_seen:
                self.donate_seen = True
                self.case_route = "shop"
                self.case_command_at = time.monotonic() + 0.35
            elif data.get("c") == 1 and self.case_route in ("shop", "transition"):
                self.case_route = "transition"
                self.case_command_at = time.monotonic() + 0.65
        elif interface == 127 and step == "close" and data.get("o") == 1:
            if api.session.send_json(127, {"c": 1}, packet_name="interface_donat_menu_close"):
                self._finish("ok")
            else:
                self.fail("Не удалось закрыть меню доната")

    def _navigate_cases(self, api, now):
        # Only navigate. The spin still requires a positive free count for case 43.
        if self.case_route == "reward":
            if not self.reward_closed:
                if not api.session.send_json(74, {"c": 1}, packet_name="interface_close_reward"):
                    self.fail("Не удалось закрыть /reward перед /casedonate")
                    return
                self.reward_closed = True
                self.case_command_at = now + 0.5
                return
            self.case_route = "casedonate"
            self.case_command_at = now + 3
            self._publish("running", stage="Меню кейсов · /casedonate")
            api.sendchat("/casedonate")
        elif self.case_route == "casedonate":
            self.case_route = "donate"
            self.case_command_at = now + 3
            self._publish("running", stage="Ожидание магазина · /donate")
            api.sendchat("/donate")
        elif self.case_route == "shop":
            # First Donate2 navigation action used by CBT2.
            self.case_route = "transition"
            self.case_command_at = now + 1.5
            self._publish("running", stage="Переход из магазина в кейсы")
            if not api.session.send_json(127, {"c": 3}, packet_name="interface_cbt2"):
                self.fail("Не удалось запросить раздел кейсов")
        elif self.case_route in ("donate", "transition"):
            self.case_route = "requested"
            self.case_command_at = self.deadline
            self._publish("running", stage="Запрос списка бесплатных кейсов")
            if not api.session.send_json(73, {"t": 1}, packet_name="interface_case_open"):
                self.fail("Не удалось запросить список кейсов")

    def _handle_cases(self, api, data):
        step = self.step
        if step == "cases" and data.get("c") != 1:
            self.case_menu_seen = True
            counts = data.get("cc")
            if not isinstance(counts, list):
                return
            available = any(
                isinstance(item, dict) and str(item.get("id")) == str(CASE_ID)
                and str(item.get("cot")).isdecimal() and int(item["cot"]) > 0
                for item in counts
            )
            if not available:
                self.fail("Сервер не показал бесплатный кейс 43")
                return
            self._schedule("case_selected", 73, {"cs": CASE_ID, "t": 1})
        elif step == "case_selected" and data.get("t") == 1 and data.get("cs", CASE_ID) == CASE_ID:
            self._schedule("case_result", 73, {"cs": CASE_ID, "t": 2, "type": 1})
        elif step == "case_result" and data.get("t") == 2 and data.get("s") == 1:
            prizes = data.get("pr")
            if isinstance(prizes, list):
                prizes = [p.get("id", p.get("awardId", p.get("i"))) if isinstance(p, dict) else p
                          for p in prizes]
                prizes = [int(p) if isinstance(p, str) and p.isdecimal() else p for p in prizes]
            if not isinstance(prizes, list) or not prizes or not all(type(p) is int and p > 0 for p in prizes):
                self.fail("Сервер вернул неизвестный формат наград кейса")
                return
            self.prizes = list(prizes)
            self._schedule("collection", 73, {"bt1": self.prizes, "t": 3})
        elif step == "collection" and data.get("t") == 3 and data.get("s") == 1:
            self.collected = True
            self._schedule("close", 73, {"d": 1, "t": 4})
