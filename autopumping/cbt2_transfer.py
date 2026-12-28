"""Single-account CBT2 ruble-transfer automation (ZBT2 only).

The bot converts only the BC needed for the fixed ATM transfer. The custom
Donate2 confirmation payload is based on the observed successful in-game flow;
conversion is sent once and considered complete only after the server reports
both the expected BC deduction and ruble balance increase.
"""
from __future__ import annotations

import math
import re
import time
from typing import Any

import stations

ZBT2_ENDPOINT = ("80.66.82.19", 7030)
ATM_POSITION = (-2653.08, 2005.43, 9.66)
DESTINATION_ACCOUNT = "1"
TRANSFER_AMOUNT = 888_888
TRANSFER_FEE_RATE = 0.015
DEPOSIT_FEE_RATE = 0.01
# Covers 888,888 ₽ plus the observed 1.5% cash-out/transfer-side commission and
# the observed 1% cash-deposit commission, with a small rounding cushion.
RUBLES_TO_CONVERT = math.ceil(
    math.ceil(TRANSFER_AMOUNT * (1.0 + TRANSFER_FEE_RATE)) / (1.0 - DEPOSIT_FEE_RATE)
) + 1
BC_PER_RUBLE = 1000
BC_TO_CONVERT = math.ceil(RUBLES_TO_CONVERT / BC_PER_RUBLE)
CONVERSION_RUBLES = BC_TO_CONVERT * BC_PER_RUBLE

_ACTIVE_DIALOG_IDS = {0xFFFF, 0xFFFE, -1, None}


def _clean(value: Any) -> str:
    text = re.sub(r"\{[0-9a-fA-F]{6}\}", "", str(value or ""))
    return " ".join(text.replace("\r", "\n").split()).casefold()


def _rows(dialog: dict) -> list[str]:
    text = str(dialog.get("dialog_info") or "")
    rows = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while rows and not rows[-1].strip():
        rows.pop()
    if dialog.get("dialog_style") == 5:
        rows = rows[1:]
    return rows


def _dialog_open(dialog: Any) -> bool:
    return (
        isinstance(dialog, dict)
        and dialog.get("dialog_id") not in _ACTIVE_DIALOG_IDS
        and bool(dialog.get("dialog_title") or dialog.get("dialog_info"))
    )


def _dialog_signature(dialog: dict) -> tuple:
    return (
        dialog.get("dialog_id"), dialog.get("updated_at"), dialog.get("dialog_style"),
        dialog.get("dialog_title"), dialog.get("dialog_info"),
    )


def _matching_row(rows: list[str], *markers: str) -> int | None:
    targets = tuple(_clean(marker) for marker in markers)
    for index, row in enumerate(rows):
        value = _clean(row)
        if all(marker in value for marker in targets):
            return index
    return None


class CBT2MoneyTransfer:
    """Level-3 → BC conversion → Нижегородск ATM → exact account transfer.

    ``on_interface``/``on_text`` are cheap callbacks; ``tick`` performs at most
    one network action each invocation. The worker must call this only for the
    exact ZBT2 endpoint and only after the existing homeless-case progression
    has reached level 3.
    """

    def __init__(self, ip: str, port: int, *, note_fn=None, log_fn=None):
        self.ip = str(ip).strip()
        self.port = int(port)
        self.enabled = (self.ip, self.port) == ZBT2_ENDPOINT
        self._note = note_fn or (lambda _message: None)
        self._log = log_fn or (lambda _message: None)
        self.state = "idle" if self.enabled else "disabled"
        self.failed_reason: str | None = None
        self.started_at = time.monotonic()
        self._next_action_at = 0.0
        self._movement_started = False
        self._interaction_attempts = 0
        self._last_dialog_sig = None
        self._dialog_action_at = 0.0
        self._donate_open = False
        self._donate_payload: dict | None = None
        self._currency_page_seen = False
        self._currency_page_requested = False
        self._conversion_sent = False
        self._latest_bc_balance: int | None = None
        self._conversion_bc_before: int | None = None
        self._conversion_cash_before: int | None = None
        self._conversion_bc_confirmed = False
        self._conversion_cash_confirmed = False
        self._conversion_success_dialog = False
        self._custom_amount_dialog_seen = False
        self._conversion_deadline = 0.0
        self._last_text = ""
        self._transfer_submitted = False
        self._transfer_confirmed = False
        self._deposit_submitted = False
        self._last_sent = None
        self.trace: list[str] = []

    def _record(self, message: str) -> None:
        line = f"[{time.strftime('%H:%M:%S', time.gmtime())}] [{self.state}] {str(message)[:300]}"
        self.trace.append(line)
        self.trace = self.trace[-100:]
        try:
            self._log(line)
        except Exception:
            pass

    def _fail(self, reason: str) -> None:
        if self.state in ("done", "partial", "disabled"):
            return
        self.failed_reason = str(reason)[:300]
        self.state = "partial"
        self._record("ОСТАНОВКА: " + self.failed_reason)
        try:
            self._note("CBT2 перевод остановлен без повторной отправки денег: " + self.failed_reason)
        except Exception:
            pass

    def on_interface(self, interface_id: int, data: dict) -> None:
        if not self.enabled or not isinstance(data, dict):
            return
        if interface_id == 127:
            self._donate_open = not (data.get("c") == 1 and data.get("o") != 1)
            self._donate_payload = dict(data)
            if isinstance(data.get("bc"), int) and not isinstance(data.get("bc"), bool):
                self._latest_bc_balance = int(data["bc"])
            if (self.state == "currency_page_wait"
                    and (data.get("pg") == 7 or data.get("cmd") == 3)
                    and self._donate_open):
                # Some ZBT2 replies acknowledge cmd=3 without echoing its pg field.
                self._currency_page_seen = True
                self._record(f"Страница «Валюта» открыта: {_compact(data)}")
            if self._conversion_sent and isinstance(data.get("bc"), int):
                if data["bc"] <= int(self._conversion_bc_before or 0) - BC_TO_CONVERT:
                    self._conversion_bc_confirmed = True
                    self._record(f"Сервер подтвердил списание BC: остаток {data['bc']}")
            if self.state.startswith("currency_") or self._conversion_sent:
                self._record(f"Ответ Donate2: {_compact(data)}")
        elif interface_id == 128 and self._conversion_sent:
            if data.get("c") != 1 or data.get("o") == 1:
                self._conversion_success_dialog = True
                self._record("Получено серверное окно успешной конвертации (Congratulate)")
        elif interface_id == 108 and self.state == "currency_offer_wait":
            if data.get("c") != 1 or data.get("o") == 1:
                self._custom_amount_dialog_seen = True
                self._record("Интерфейс подтверждения пользовательской суммы открыт")

    def on_text(self, text: str) -> None:
        if not self.enabled or not text:
            return
        self._last_text = str(text)[:400]
        low = _clean(text)
        if "недостаточно денег" in low or "недостаточно средств" in low:
            if self._transfer_submitted or self._deposit_submitted:
                self._fail("сервер сообщил о нехватке денег; действие не повторяется автоматически")
        if self._transfer_submitted and any(word in low for word in ("перевод выполнен", "перевод успешно", "вы перевели")):
            self._transfer_confirmed = True
            self.state = "done"
            self._record("Сервер подтвердил безналичный перевод ровно 888888 ₽ на счёт 1")

    def _send_currency_navigation(self, api, now: float) -> bool:
        try:
            sent = api.session.send_json(
                127, {"cmd": 3, "pg": 7}, packet_name="interface_currency_page"
            )
        except Exception:
            sent = False
        if not sent:
            self._fail("не удалось открыть страницу «Валюта»; BC не списывались")
            return False
        self._currency_page_requested = True
        self.state = "currency_page_wait"
        self._record("Открыта страница Donate2 pg=7 для внутриигровой конвертации")
        self._next_action_at = now + 0.5
        return True

    def tick(self, api, *, auth_state: str, level: int, progression_state: str,
             bc_balance: int | None = None, spawn_position=None, manual_busy=False) -> None:
        if not self.enabled or self.state in ("done", "partial", "disabled"):
            return
        if auth_state not in ("authenticated", "submitted") or manual_busy:
            return
        now = time.monotonic()
        if now < self._next_action_at:
            return
        if isinstance(bc_balance, int) and not isinstance(bc_balance, bool):
            self._latest_bc_balance = int(bc_balance)
        if level < 3 or progression_state != "done":
            self.state = "wait_level3"
            return
        if self.state in ("idle", "wait_level3"):
            self.state = "check_cash"
            self._record("Подтверждён 3 уровень; подготовка перевода на ЗБТ 2")

        try:
            cash = int(api.getbotmoney() or 0)
        except Exception:
            cash = 0

        if self._conversion_sent:
            if (not self._conversion_cash_confirmed
                    and self._conversion_cash_before is not None
                    and cash >= self._conversion_cash_before + CONVERSION_RUBLES):
                self._conversion_cash_confirmed = True
                self._record(f"Баланс рублей увеличился на ожидаемую сумму: {cash} ₽")
            if (self._conversion_bc_confirmed and self._conversion_cash_confirmed
                    and self._conversion_success_dialog):
                self.state = "move_atm"
                self._record(
                    f"Конвертация подтверждена: списано не менее {BC_TO_CONVERT} BC, "
                    f"зачислено {CONVERSION_RUBLES} ₽"
                )
                self._next_action_at = now + 0.5
                return
            if now >= self._conversion_deadline:
                self._fail(
                    "после единственной отправки конвертации не подтверждены одновременно "
                    "списание BC, зачисление рублей и окно успеха; повтор не выполняется"
                )
                return

        if self.state == "check_cash":
            if cash >= RUBLES_TO_CONVERT:
                self.state = "move_atm"
                self._record(f"Наличных достаточно для комиссии: {cash} ₽")
            else:
                if bc_balance is None or int(bc_balance) < BC_TO_CONVERT:
                    available = "не прочитан" if bc_balance is None else str(int(bc_balance))
                    self._fail(
                        f"для перевода {TRANSFER_AMOUNT} ₽ с комиссиями нужно {BC_TO_CONVERT} BC, "
                        f"доступно {available}"
                    )
                    return
                try:
                    api.sendchat("/donate")
                except Exception as exc:
                    self._fail("не удалось открыть Donate2 (" + type(exc).__name__ + ")")
                    return
                self.state = "currency_open_wait"
                self._conversion_bc_before = int(bc_balance)
                self._conversion_cash_before = cash
                self._conversion_deadline = now + 30.0
                self._record(
                    f"Открыт Donate2 для внутриигрового обмена {BC_TO_CONVERT} BC "
                    f"на {CONVERSION_RUBLES} ₽; без внешней покупки"
                )
                self._next_action_at = now + 0.25
                return

        if self.state == "currency_open_wait":
            if self._donate_open:
                sent = self._send_currency_navigation(api, now)
                if not sent:
                    return
            elif now >= self._conversion_deadline:
                self._fail("Donate2 не открылся; BC не списывались")
                return
            else:
                self._next_action_at = now + 0.4
            return

        if self.state == "currency_page_wait":
            if self._currency_page_seen:
                try:
                    sent = api.session.send_json(
                        127, {"cmd": 4, "id": 16, "pg": 7},
                        packet_name="interface_currency_custom_offer",
                    )
                except Exception:
                    sent = False
                if not sent:
                    self._fail("не удалось выбрать карточку «Любая сумма»; BC не списывались")
                    return
                self.state = "currency_offer_wait"
                self._record("Выбрана только внутриигровая карточка «Любая сумма» (item_id=16)")
                self._next_action_at = now + 0.5
                return
            if now >= self._conversion_deadline:
                self._fail("страница валюты не подтвердилась; BC не списывались")
                return
            self._next_action_at = now + 0.4
            return

        if self.state == "currency_offer_wait":
            if not self._donate_open:
                self._fail("Donate2 закрылся до подтверждения суммы; BC не списывались")
                return
            if not self._custom_amount_dialog_seen:
                self._next_action_at = now + 0.4
                return
            if self._latest_bc_balance is None or self._latest_bc_balance < BC_TO_CONVERT:
                self._fail("актуальный баланс BC ниже суммы конвертации; подтверждение не отправлено")
                return
            # The recorded successful custom exchange sends this exact interface
            # response when the player presses Buy in the amount confirmation UI.
            try:
                sent = api.session.send_json(
                    108,
                    {"b": 1, "spec": 4, "value": CONVERSION_RUBLES},
                    packet_name="interface_currency_custom_conversion",
                )
            except Exception:
                sent = False
            if not sent:
                self._fail("не удалось отправить подтверждение конвертации; повтор не выполняется")
                return
            self._conversion_sent = True
            self._conversion_bc_before = self._latest_bc_balance
            self.state = "currency_conversion_wait"
            self._conversion_deadline = now + 30.0
            self._record(
                f"Однократно подтверждена конвертация {CONVERSION_RUBLES} ₽ "
                f"за {BC_TO_CONVERT} BC (interface 108, spec=4)"
            )
            self._next_action_at = now + 0.5
            return

        if self.state == "currency_conversion_wait":
            self._next_action_at = now + 0.5
            return

        if self.state == "move_atm":
            position = api.getbotposition()
            if not isinstance(position, (tuple, list)) or len(position) != 3:
                self._fail("не удалось прочитать позицию персонажа")
                return
            try:
                position = tuple(float(x) for x in position)
            except (TypeError, ValueError):
                self._fail("позиция персонажа некорректна")
                return
            station = stations.station_at(position)
            # The only allowed bank branch/target is the ATM at Нижегородск.
            self._record(f"Позиция {tuple(round(v, 2) for v in position)}, вокзал={station or 'не распознан'}")
            if math.dist(position, ATM_POSITION) <= 3.0:
                self.state = "interact_atm"
                return
            # The route may begin at a different spawn; its only destination is
            # the single verified ATM point in Нижегородск.
            try:
                movement = api.MoveToCoord(*ATM_POSITION, mode="walk", stop_on_dialog=True)
                self._movement_started = True
                self.state = "walk_to_atm"
                self._record(f"Иду к банкомату вокзала Нижегородск {ATM_POSITION}; движение ID {movement}")
                self._next_action_at = now + 3.0
                return
            except Exception as exc:
                self._fail("не удалось запустить движение к банкомату (" + type(exc).__name__ + ")")
                return

        if self.state == "walk_to_atm":
            position = api.getbotposition()
            if isinstance(position, (tuple, list)) and len(position) == 3:
                try:
                    if math.dist(tuple(map(float, position)), ATM_POSITION) <= 3.0:
                        self.state = "interact_atm"
                except (TypeError, ValueError):
                    pass
            if self.state == "walk_to_atm" and api.getbottargetposition() is None:
                # Movement ended before reaching the verified ATM point.
                self._movement_started = False
                self.state = "move_atm"
            return

        dialog = api.GetDialog()
        if self.state == "interact_atm":
            if _dialog_open(dialog):
                title = _clean(dialog.get("dialog_title"))
                if "банкомат" in title:
                    self.state = "atm_menu"
                else:
                    self._fail("у банкомата открылся неизвестный диалог; кнопки не нажимаются")
                    return
            elif self._interaction_attempts < 2:
                position = api.getbotposition()
                if not isinstance(position, (tuple, list)) or len(position) != 3:
                    self.state = "move_atm"
                    return
                if math.dist(tuple(map(float, position)), ATM_POSITION) > 3.0:
                    self.state = "move_atm"
                    return
                api.pickup_interact(18)
                self._interaction_attempts += 1
                self._record(f"Отправлено действие взаимодействия 18 у ATM ({self._interaction_attempts}/2)")
                self._next_action_at = now + 2.0
                return
            else:
                self._fail("меню банкомата не появилось после двух взаимодействий")
                return

        if not _dialog_open(dialog):
            if self._transfer_submitted:
                if now - self._dialog_action_at > 20.0:
                    self._fail("после отправки перевода не получено подтверждение сервера")
            return

        signature = _dialog_signature(dialog)
        if signature == self._last_dialog_sig and now - self._dialog_action_at < 1.5:
            return
        title = _clean(dialog.get("dialog_title"))
        text = _clean(dialog.get("dialog_info"))
        style = dialog.get("dialog_style")
        rows = _rows(dialog)
        joined = _clean(" ".join([title, text, str(dialog.get("dialog_button1") or ""), str(dialog.get("dialog_button2") or "")]))

        def respond_row(index: int, note: str) -> None:
            if style not in (2, 4, 5):
                self._fail("список банкомата пришёл в неподдерживаемом формате")
                return
            sent = api.SendDialogResponse(r=1, l=index)
            if not sent:
                self._fail("движок не отправил ответ на диалог банкомата")
                return
            self._last_dialog_sig = signature
            self._dialog_action_at = now
            self._record(note)
            self._next_action_at = now + 0.6

        if "банкомат" in title or ("банковский счет" in joined and self.state in ("atm_menu", "deposit_menu")):
            deposit = _matching_row(rows, "положить", "банков")
            transfer = _matching_row(rows, "безналич")
            if self.state in ("atm_menu", "deposit_menu"):
                if self._deposit_submitted:
                    if transfer is not None:
                        self.state = "transfer_menu"
                    else:
                        self._fail("после депозита не распознано меню банкомата")
                    return
                if deposit is not None:
                    self.state = "deposit_amount_menu"
                    respond_row(deposit, "Выбран депозит на основной банковский счёт")
                    return
            if transfer is not None:
                self.state = "transfer_account"
                respond_row(transfer, "Выбран пункт «Безналичный перевод»")
                return

        if self.state == "deposit_amount_menu" or ("выберите сумму" in joined and not self._transfer_submitted):
            # Prefer the explicit custom amount row. Never approximate the target.
            custom = _matching_row(rows, "другая сумма")
            exact = _matching_row(rows, str(RUBLES_TO_CONVERT))
            if custom is not None:
                self.state = "deposit_custom_amount"
                respond_row(custom, "Выбрана ручная сумма депозита")
                return
            if exact is not None:
                self._fail("точная сумма попала в список; автоматический депозит остановлен для исключения комиссионной ошибки")
                return

        if self.state == "deposit_custom_amount" and style in (1, 3):
            sent = api.SendDialogResponse(r=1, text=str(RUBLES_TO_CONVERT))
            if not sent:
                self._fail("не удалось отправить сумму депозита")
                return
            self._last_dialog_sig = signature
            self._dialog_action_at = now
            self._deposit_submitted = True
            self.state = "deposit_wait_result"
            self._record(f"Введена сумма депозита {RUBLES_TO_CONVERT} ₽ (комиссия по экрану 1%)")
            self._next_action_at = now + 2.0
            return

        if self.state in ("transfer_menu", "deposit_wait_result") and _matching_row(rows, "безналич") is not None:
            respond_row(_matching_row(rows, "безналич"), "Выбран пункт «Безналичный перевод»")
            self.state = "transfer_account"
            return

        if self.state in ("transfer_menu", "transfer_account") and style in (1, 3):
            if "счет" in joined or "счёт" in joined or "номер" in joined:
                sent = api.SendDialogResponse(r=1, text=DESTINATION_ACCOUNT)
                if not sent:
                    self._fail("не удалось отправить номер счёта 1")
                    return
                self._last_dialog_sig = signature
                self._dialog_action_at = now
                self.state = "transfer_amount"
                self._record("Введён номер получателя: счёт 1")
                self._next_action_at = now + 0.6
                return

        if self.state in ("transfer_amount", "transfer_account") and "выберите сумму" in joined:
            custom = _matching_row(rows, "другая сумма")
            if custom is None:
                self._fail("в меню перевода не найден пункт ввода точной суммы")
                return
            self.state = "transfer_amount"
            respond_row(custom, "Выбран ввод точной суммы безналичного перевода")
            return

        if self.state in ("transfer_amount", "transfer_account") and style in (1, 3):
            if "сумм" in joined or "перевод" in joined:
                sent = api.SendDialogResponse(r=1, text=str(TRANSFER_AMOUNT))
                if not sent:
                    self._fail("не удалось отправить сумму перевода")
                    return
                self._last_dialog_sig = signature
                self._dialog_action_at = now
                self._transfer_submitted = True
                self.state = "transfer_wait_result"
                self._record(f"Единожды отправлена сумма перевода {TRANSFER_AMOUNT} ₽ на счёт 1")
                self._next_action_at = now + 2.0
                return

        if "успеш" in joined and self._transfer_submitted:
            self._transfer_confirmed = True
            self.state = "done"
            self._record("Диалог сервера подтвердил успешный перевод")
            return

        # Some ATM versions ask for a final confirmation. Only accept it when
        # both the exact recipient and exact amount are visible in that dialog.
        if (
            self._transfer_submitted
            and str(TRANSFER_AMOUNT) in joined.replace(" ", "")
            and DESTINATION_ACCOUNT in joined
            and any(word in joined for word in ("подтвердить", "перевести", "отправить"))
        ):
            sent = api.SendDialogResponse(r=1, i="")
            if sent:
                self._last_dialog_sig = signature
                self._dialog_action_at = now
                self._record("Подтверждён только показанный сервером перевод 888888 ₽ на счёт 1")
                self._next_action_at = now + 0.8
                return
            self._fail("не удалось подтвердить точный перевод в диалоге")
            return

        # Deposit confirmation may be a standard list dialog with a dedicated
        # «Положить» button. Accept only a dialog whose title/body matches ATM.
        if self.state == "deposit_custom_amount" and "положить" in joined and style in (2, 4, 5):
            custom = _matching_row(rows, "другая сумма")
            if custom is not None:
                respond_row(custom, "Выбрана ручная сумма депозита")
                return

        self._last_dialog_sig = signature
        self._record(f"Неизвестный ATM диалог (id={dialog.get('dialog_id')}, style={style}); остановка без ответа")
        self._fail("диалог банкомата не совпал с известными экранами; ответ не отправлялся")

    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "state": self.state,
            "endpoint": f"{self.ip}:{self.port}",
            "atm": "Нижегородск",
            "atm_position": list(ATM_POSITION),
            "destination_account": DESTINATION_ACCOUNT,
            "transfer_amount": TRANSFER_AMOUNT,
            "rubles_to_convert": RUBLES_TO_CONVERT,
            "conversion_rubles": CONVERSION_RUBLES,
            "bc_to_convert": BC_TO_CONVERT,
            "conversion_sent": self._conversion_sent,
            "conversion_bc_confirmed": self._conversion_bc_confirmed,
            "conversion_cash_confirmed": self._conversion_cash_confirmed,
            "conversion_success_dialog": self._conversion_success_dialog,
            "deposit_submitted": self._deposit_submitted,
            "transfer_submitted": self._transfer_submitted,
            "transfer_confirmed": self._transfer_confirmed,
            "failed_reason": self.failed_reason,
            "last_sent": self._last_sent,
            "trace": list(self.trace),
            "summary": self.summary(),
        }

    def summary(self) -> str:
        if not self.enabled:
            return "выключено (доступно только на ЗБТ 2)"
        if self.state == "done":
            return f"✅ Перевод {TRANSFER_AMOUNT:,} ₽ на счёт 1 подтверждён сервером".replace(",", " ")
        if self.state == "partial":
            return "⚠️ Перевод остановлен: " + str(self.failed_reason or "неизвестная причина")
        return (
            f"⏳ {self.state}: конвертация {BC_TO_CONVERT} BC → {CONVERSION_RUBLES:,} ₽, "
            f"затем перевод {TRANSFER_AMOUNT:,} ₽ на счёт 1"
        ).replace(",", " ")


def _compact(data: dict) -> str:
    # Keep diagnostics bounded and avoid serializing arbitrary profile data.
    safe = {key: data[key] for key in ("o", "c", "cmd", "pg", "item", "iid", "id", "bc") if key in data}
    return str(safe)
