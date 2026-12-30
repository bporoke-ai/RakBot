"""Post-tutorial quest chain used by the headless Uncle Slav worker.

The ZIP contains a Windows GUI plus a relay which implements the commands
``/questchain``, ``/questbank``, ``/rewardauto`` and the parking commands
locally.  This module is the headless equivalent: it consumes the same server
interfaces and performs the corresponding PyRakBR actions directly.  It does
not run the Windows client or the relay.

The important invariant is that ``completed`` is published only after the
last post-story operation has been acknowledged by the server.  A sent chat
command, an open menu, or the tutorial reward alone is never completion.
"""
from __future__ import annotations

from collections import deque
import math
import re
import secrets
import string
import time


COLOR_RE = re.compile(r"\{[0-9A-Fa-f]{6,8}\}")
SERVER_COMMANDS = frozenset({"/bank", "/casedonate", "/gps", "/quest", "/reward", "/sellcar"})

# These are the fixed points used by the ZIP for the first post-tutorial
# helper.  Live GPS markers always take precedence over these fallbacks.
QUEST_HELPERS = (
    (1815.84, 2509.75, 14.70),
    (2742.15, -2434.43, 21.78),
    (-2654.13, 1993.22, 10.00),
    (-2157.36, 1571.38, 9.88),
    (-2433.26, 187.37, 26.10),
    (845.07, 788.32, 13.48),
)
TUTORIAL_HELPER_POINTS = (
    (2743.3, -2432.9, 21.8),
    (2742.3, -2434.4, 21.8),
    (2741.7, -2434.3, 21.8),
    (2743.3, -2434.7, 21.8),
)
BANK_INTERIOR = (2890.47, 2487.49, 1051.04)
BANK_EXIT = (2892.55, 2483.04, 1051.04)
CLOTHES_STORE_FALLBACK = ((-2427.04, 1128.51, 10.87), (-2425.61, 1127.82, 10.86), 963)
# Confirmed entrance/exit pickups from the ZIP for the two banks for which
# the reference has a telephone log.  Other banks use live pickups only.
BANK_PICKUPS = {
    3: ((1850.93, 2037.30, 16.40), 45, 63),
    5: ((-2113.00, 2167.77, 58.72), 66, 68),
}


def plain(value):
    return COLOR_RE.sub("", str(value or "")).strip()


def folded(value):
    return " ".join(plain(value).casefold().split())


def valid_point(value):
    if not isinstance(value, (tuple, list)) or len(value) != 3:
        return None
    try:
        result = tuple(float(item) for item in value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(item) and abs(item) < 10000 for item in result):
        return None
    return result


def _rows(info):
    return str(info or "").replace("\r\n", "\n").split("\n")


def _row_label(row):
    return plain(row).split("\t", 1)[0].strip()


def _numbered_row(row):
    match = re.match(r"^(\d+)\.\s*(.*)$", _row_label(row))
    return (int(match.group(1)), match.group(2).strip()) if match else None


class PostQuestController:
    """Event-driven, headless adaptation of the ZIP post-story state machine.

    Observers only enqueue data.  All network writes happen in ``tick`` or in
    an action executed by it, so a synchronous engine callback cannot recurse
    into another controller action while the worker holds its event lock.
    """

    def __init__(self, *, clock=time.monotonic, start_delay=20.0, trace=None):
        self.clock = clock
        self.start_delay = max(0.0, float(start_delay))
        self.trace = trace or (lambda message: None)
        self.api = None
        self._now = 0.0
        self._events = deque()
        self._actions = []
        self._action_seq = 0
        self._init_state()

    def _init_state(self):
        self.active = False
        self.completed = False
        self.completed_at = None
        self.failed = False
        self.error = None
        self.phase = "idle"
        self.status = "Постсюжетная цепочка не запущена"
        self.chain_step = "bank"
        self.goal = ""
        self._start_at = 0.0

        # Initial bank / skin / accessory quests.
        self.bank_done = False
        self.skin_done = False
        self.shop_done = False
        self.bank_goal_active = False
        self.bank_gps_requested = False
        self.bank_quest_requested = False
        self.bank_phase = None
        self.bank_phase_since = 0.0
        self.bank_open_attempts = 0
        self.bank_pickup_attempts = 0
        self.bank_marker = None
        self.bank_number = None
        self.bank_pickups = None
        self.bank_entry_point = None
        self.bank_entry_pickup = None
        self.bank_exit_point = None
        self.bank_exit_pickup = None
        self.bank_entry_seen = False
        self.bank_exit_target = BANK_EXIT
        self.bank_helper_marker = None
        self.bank_attempts = 0
        self.bank_reward_retry = 0
        self.bank_state = None
        self.bank_name = None
        self.bank_pin = None
        self.bank_scan = None
        self.bank_accept = None
        self.quest_reward_pending = False
        self.quest_helper_marker = None
        self.helper_return = False
        self.skin_requested = False
        self.shop_requested = False
        self.quest_shop_kind = None
        self.quest_shop_confirmed = False
        self.quest_shop_selection_started = False
        self.quest_shop_ui = 0
        self.quest_shop_open_requested = False
        self.next_shop = None
        self.next_shop_marker = None
        self.next_shop_entry = None
        self.next_shop_pickups = {}
        self.next_shop_phase = None
        self.next_shop_action_at = 0.0
        self.next_shop_attempts = 0
        self.next_shop_gps_requested = False
        self.next_shop_gps_attempts = 0

        # Post reward / case / vehicle state.  Names mirror the reference
        # relay to make the adaptation straightforward to audit.
        self.post_phase = None
        self.post_rewards = {}
        self.post_pending = None
        self.post_pending_since = 0.0
        self.post_cars = []
        self.post_case_count = 0
        self.post_case_opened = 0
        self.post_bonus_pending = False
        self.post_cases_checked = False
        self.post_final_case_checked = False
        self.post_need_loot = False
        self.post_car_quest_done = False
        self.post_parking_car = None
        self.post_balance = None
        self.post_balance_delta = 0
        self.post_cash_since = 0.0
        self.post_cash_ui73_closed = False
        self.post_reward_after_sale = False
        self.post_reward_retry = False
        self.post_command_next_at = 0.0
        self.post_open_wait = None
        self.post_claim_retries = 0
        self.post_parking_marker = None
        self.post_gps_requested = False
        self.post_sale_retries = 0
        self.post_next_load_at = 0.0
        self.parking_stage = None
        self.parking_due = 0.0
        self.parking_attempts = 0
        self.parking_pickup = None
        self.parking_retry_count = 0

        # Optional bank transfer supported by the ZIP through the environment.
        self.transfer_state = None
        self.transfer_due = 0.0
        self.transfer_source = None
        self.transfer_amount = None
        self.transfer_cash = None

        self._quest_menu_pick = None
        self._gps_target_kind = None
        self._gps_waiting = False
        self._textdraws = set()
        self._snapshot = {}
        self._nav_target = None
        self._nav_kind = None
        self._nav_move = None
        self._nav_retry_at = 0.0
        self._nav_attempts = 0
        self._last_dialog = None
        self._last_dialog_at = -1000.0
        self._last_goal_event = None

    # ------------------------------------------------------------------
    # Public observer API.  These methods deliberately do no network I/O.
    # ------------------------------------------------------------------
    def start(self, api, *, now=None):
        if self.active or self.completed or self.failed:
            return False
        self.api = api
        self._now = self.clock() if now is None else float(now)
        self.active = True
        self.phase = "starting"
        self.chain_step = "bank"
        self._start_at = self._now + self.start_delay
        self.status = "Сюжет завершён; жду финальных уведомлений перед помощником"
        self._note(self.status)
        return True

    def disconnect(self):
        self.active = False
        self._events.clear()
        self._actions.clear()
        self._nav_target = None
        self._nav_move = None
        if not self.completed and not self.failed:
            self.status = "Соединение закрыто до завершения постсюжетной цепочки"

    def fail(self, message):
        if self.completed or self.failed:
            return
        self.failed = True
        self.active = False
        self.phase = "error"
        self.error = str(message)[:300]
        self.status = "Постсюжетная цепочка остановлена: " + self.error
        self._events.clear()
        self._actions.clear()
        self._nav_target = self._nav_kind = self._nav_move = None
        self._note(self.status)

    def _complete(self, message):
        if self.completed:
            return
        self.completed = True
        self.active = False
        self.completed_at = self._now
        self.phase = "done"
        self.status = str(message)
        self._events.clear()
        self._actions.clear()
        self._nav_target = self._nav_kind = self._nav_move = None
        self._note(self.status)

    def snapshot(self):
        return {
            "active": self.active,
            "phase": self.phase,
            "step": self.chain_step,
            "post_phase": self.post_phase,
            "status": self.status,
            "goal": self.goal,
            "completed": self.completed,
            "completed_at": self.completed_at,
            "failed": self.failed,
            "error": self.error,
            "bank_done": self.bank_done,
            "skin_done": self.skin_done,
            "shop_done": self.shop_done,
            "cars": len(self.post_cars),
            "cases_opened": self.post_case_opened,
        }

    def observe_ui(self, screen, data):
        if self.active and isinstance(data, dict):
            self._events.append(("ui", int(screen), data))

    def observe_quest(self, text):
        if self.active:
            self._events.append(("ui", 39, {"o": 1, "mq": str(text or "")}))

    def observe_dialog(self, title, info, button1="", button2=""):
        if self.active:
            self._events.append(("dialog", str(title or ""), str(info or ""), str(button1 or ""), str(button2 or "")))

    def observe_chat(self, message):
        if self.active:
            self._events.append(("chat", str(message or "")))

    def observe_notification(self, text):
        if self.active:
            self._events.append(("notification", str(text or "")))

    def observe_npc(self, name, text, choices, *, ui=False):
        if self.active:
            self._events.append(("npc_ui" if ui else "npc", str(name or ""), str(text or ""), choices))

    def observe_map_icon(self, icon_id, xyz, marker_type=0, style=0):
        if self.active:
            self._events.append(("map", int(icon_id), xyz, int(marker_type or 0), int(style or 0)))

    def observe_textdraw(self, textdraw_id, text="", selectable=False):
        if self.active:
            self._events.append(("textdraw", int(textdraw_id), str(text or ""), bool(selectable)))

    def observe_textdraw_hide(self, textdraw_id):
        if self.active:
            self._events.append(("textdraw_hide", int(textdraw_id)))

    # ------------------------------------------------------------------
    # Action queue and small PyRakBR adapter.
    # ------------------------------------------------------------------
    def _note(self, message):
        try:
            self.trace(str(message)[:500])
        except Exception:
            pass

    def _later(self, delay, kind, *args):
        self._action_seq += 1
        self._actions.append((self._now + max(0.0, float(delay)), self._action_seq, kind, args))

    def _send_json(self, screen, data, delay=0.0):
        if delay:
            self._later(delay, "ui", int(screen), data)
            return
        session = getattr(self.api, "session", None)
        sender = getattr(session, "send_json", None)
        if not callable(sender):
            sender = getattr(self.api, "send_json", None)
        if not callable(sender):
            raise RuntimeError("PyRakBR interface sender is unavailable")
        try:
            result = sender(int(screen), data, packet_name="interface_post_response")
        except TypeError:
            # BotAPI.send_json in the pinned engine has no packet_name argument;
            # SampSession.send_json does.  Keep both headless APIs supported.
            result = sender(int(screen), data)
        if result is False:
            raise RuntimeError("PyRakBR rejected interface response")
        return result

    def _send_command(self, command, delay=0.0):
        if delay:
            self._later(delay, "command", command)
            return
        if command not in SERVER_COMMANDS:
            raise ValueError("only server commands may be sent to the game server")
        self.api.sendchat(command)

    def _run_actions(self):
        # A bounded batch prevents a malformed server response from creating an
        # endless synchronous loop inside one worker iteration.
        for _ in range(300):
            due = [item for item in self._actions if item[0] <= self._now]
            if not due:
                return
            item = min(due, key=lambda value: (value[0], value[1]))
            self._actions.remove(item)
            _, _, kind, args = item
            try:
                self._execute(kind, *args)
            except Exception as exc:
                self.fail(f"{kind}: {type(exc).__name__}")
                self._actions.clear()
                return

    def _execute(self, kind, *args):
        if kind == "ui":
            return self._send_json(*args)
        if kind == "command":
            return self._send_command(*args)
        if kind == "local_command":
            return self.handle_command(*args)
        if kind == "pickup":
            return self.api.SendPickup(int(args[0]))
        if kind == "interact":
            target = int(args[0])
            method = args[1] if len(args) > 1 else "interact"
            if method == "pickup":
                return self.api.SendPickup(target)
            return self.api.pickup_interact(target)
        if kind == "click":
            return self.api.sendClickTextdraw(int(args[0]))
        if kind == "npc":
            sender = getattr(self.api, "send_npc_dialog_response", None)
            if callable(sender):
                return sender(int(args[0]))
            # Some PyRakBR-compatible adapters expose only the JSON API.
            return self._send_json(63, {"bk": int(args[0])})
        if kind == "npc_ui":
            return self._send_json(63, {"bk": int(args[0])})
        if kind == "move":
            point = valid_point(args[0])
            if point is None:
                raise ValueError("invalid movement point")
            movement = self.api.MoveToCoord(*point, mode="walk", stop_on_dialog=True)
            if type(movement) is not int or movement <= 0:
                raise RuntimeError("PyRakBR rejected movement")
            self._nav_move = movement
            return movement
        raise ValueError("unknown post action")

    # ------------------------------------------------------------------
    # Event dispatch.
    # ------------------------------------------------------------------
    def tick(self, api, *, now=None, ready=True, **snapshot):
        self.api = api
        self._now = self.clock() if now is None else float(now)
        self._snapshot = snapshot
        if not self.active or self.completed or self.failed:
            return self.snapshot()
        # Server events must still be consumed while the user has manual
        # control or the server has frozen the character.  No new movement or
        # command is emitted during that pause.
        self._process_events()
        if self.completed or self.failed:
            return self.snapshot()
        if not ready:
            self.status = "Постсюжетная цепочка на паузе: жду управления персонажем"
            return self.snapshot()
        self._run_actions()
        if self.completed or self.failed:
            return self.snapshot()
        self._post_watchdog(self._now)
        self._tick_bank_scan()
        self._tick_navigation()
        self._tick_chain()
        self._run_actions()
        return self.snapshot()

    def _process_events(self):
        for _ in range(300):
            if not self._events or self.completed or self.failed:
                return
            event = self._events.popleft()
            kind = event[0]
            try:
                if kind == "ui":
                    self._handle_ui(event[1], event[2])
                elif kind == "dialog":
                    self._handle_dialog(event[1], event[2])
                elif kind == "chat":
                    self._handle_chat(event[1])
                elif kind == "notification":
                    self._handle_notification(event[1])
                elif kind in ("npc", "npc_ui"):
                    self._handle_npc(event[1], event[2], event[3], ui=kind == "npc_ui")
                elif kind == "map":
                    self._handle_map(event[1], event[2], event[3], event[4])
                elif kind == "textdraw":
                    if event[3]:
                        self._textdraws.add(event[1])
                    else:
                        self._textdraws.discard(event[1])
                elif kind == "textdraw_hide":
                    self._textdraws.discard(event[1])
            except Exception as exc:
                self.fail(f"event {kind}: {type(exc).__name__}")
                self._events.clear()
                return
        self.fail("too many queued server events")

    def _handle_ui(self, screen, data):
        if screen == 39 and data.get("o") == 1:
            self._on_goal(data.get("mq"))
        if screen == 31 and data.get("h") == "Задание выполнено":
            # This is the reward for the *current post-story quest*, not the
            # final Uncle Slav gift.  The gift arrives before start() and is
            # therefore never fed to this controller.
            self._on_quest_complete()
        if screen == 127 and type(data.get("rub")) is int:
            self.post_balance = data["rub"]
        if screen in (112, 181) and self.quest_shop_kind:
            if data.get("o") == 0 or data.get("c") == 1:
                self.quest_shop_ui = 0
            else:
                self.quest_shop_ui = screen
                if screen == 181 and self.quest_shop_open_requested:
                    self._buy_quest_shop_ui()
        if screen == 10:
            self._handle_dialog(data.get("c", ""), data.get("s", ""))
        if screen == 63 and (data.get("o") == 1 or data.get("t") == 1):
            self._handle_npc(data.get("n", ""), data.get("d", ""), data.get("b", []), ui=True)
        self._post_ui(screen, data)

    def _handle_dialog(self, title, info):
        # UI10 and SCR_DIALOG_BOX can describe the same dialog in one event
        # batch.  Suppress only that immediate duplicate: a later reopening of
        # an identical menu (notably a bank transfer) must still be handled.
        signature = (plain(title), plain(info))
        if signature == self._last_dialog and self._now - self._last_dialog_at < 0.5:
            return
        self._last_dialog = signature
        self._last_dialog_at = self._now
        self._pick_quest_menu(title, info)
        self._create_quest_bank_account(title, info)
        self._confirm_quest_shop(title, info)
        self._post_dialog(title, info)
        self._transfer_dialog(title, info)

    def _handle_chat(self, message):
        self._quest_wait_notice(message)
        self._post_confirm_sale(message)

    def _handle_notification(self, text):
        self._quest_wait_notice(text)
        self._post_confirm_sale(text)
        self._post_ui(13, {"i": text})
        folded_text = folded(text)
        if "покупкой новой одежды" in folded_text or "новый аксессуар добавлен" in folded_text:
            self.quest_shop_confirmed = True

    def _handle_npc(self, name, text, choices, *, ui=False):
        pending = self.bank_accept
        if not pending or self._now > pending[1] or "помощник" not in folded(name):
            return
        if not isinstance(choices, (list, tuple)):
            return
        # BR UI63 calls the response field ``bk``; the SAMP NPC callback uses
        # ``key``.  Accept either representation without guessing a button.
        key = next((item.get("bk", item.get("key")) for item in choices
                    if isinstance(item, dict)
                    and item.get("bk", item.get("key")) == 0), None)
        if key is None:
            return
        self._later(1.5, "npc_ui" if ui else "npc", int(key))
        self.bank_accept = (pending[0] - 1, pending[1]) if pending[0] > 1 else None
        self._note("Банковский квест: подтверждение помощника отправлено")

    def _handle_map(self, icon_id, xyz, marker_type, style):
        point = valid_point(xyz)
        if point is None or marker_type != 85:
            return
        if self.bank_scan and self.bank_scan.get("waiting_marker"):
            self._record_bank_marker(*point, marker_type)
        if self.quest_reward_pending and icon_id == 0:
            self.quest_helper_marker = point
            self.bank_helper_marker = point
            if self.helper_return and not self._nav_target:
                self.bank_phase = "to_helper"
                self._set_nav(point, "helper_reward")
        gps_phase = (self.next_shop_phase in ("gps_sent", "await_marker")
                     or self.parking_stage in ("gps_sent", "await_marker"))
        if self._gps_target_kind and (self._gps_waiting or gps_phase):
            kind = self._gps_target_kind
            self._gps_waiting = False
            self._gps_target_kind = None
            if kind == "parking":
                self.post_parking_marker = point
                self.parking_stage = "to_parking"
                self.parking_due = self._now + 90.0
                self._set_nav(point, "parking_marker")
            elif kind in ("clothes", "accessories"):
                self.next_shop = kind
                self.next_shop_marker = point
                self.next_shop_phase = "to_store"
                self.next_shop_pickups.clear()
                self._set_nav(point, "shop_marker")

    # ------------------------------------------------------------------
    # Quest goals and initial bank/skin/accessory chain.
    # ------------------------------------------------------------------
    def _on_goal(self, value):
        goal = plain(value)
        if not goal:
            return
        # UI39 and onQuestTask can both deliver the same caption.  Repeating a
        # goal must not restart GPS or clear an already confirmed purchase.
        event = (goal, self.chain_step)
        if goal == self.goal and self._last_goal_event == event:
            return
        # Include the chain step: bank, skin and shop can each legitimately
        # publish the same "return to the helper" caption after a transition.
        self._last_goal_event = event
        self.goal = goal
        key = folded(goal)
        if key == "открыть счёт в банке":
            self.bank_goal_active = True
            self.bank_state = "menu"
            self.bank_accept = None
            self.bank_quest_requested = True
            self.bank_phase = None
            self._clear_navigation()
            self._request_bank_gps()
            return
        if "магазин одежды" in key or key == "купить одежду":
            if self.chain_step != "skin":
                return
            self.quest_shop_kind = "одежды"
            self.next_shop = "clothes"
            self._reset_shop_quest()
            self._request_shop_gps("clothes")
            return
        if "магазине аксессуаров" in key:
            if self.chain_step != "shop":
                return
            self.quest_shop_kind = "аксессуаров"
            self.next_shop = "accessories"
            self._reset_shop_quest()
            self._request_shop_gps("accessories")
            return
        if key == "вернуться к помощнику":
            if self.chain_step not in ("bank", "skin", "shop"):
                return
            self.quest_reward_pending = True
            self.quest_helper_marker = None
            self.bank_helper_marker = None
            self.helper_return = True
            self.bank_reward_retry = 0
            self.bank_accept = None
            # A new goal invalidates the previous route.  In particular, do
            # not keep walking to a shop door while the server asks us to
            # leave the interior and return to the helper.
            self._clear_navigation()
            # A return-to-helper goal also means that the shop/bank interior
            # must be left before walking to the marker.
            if self.chain_step == "bank" and self.bank_phase not in (None, "await_helper_marker"):
                self.bank_phase = "exit" if self._inside() else "await_helper_marker"
            elif self.chain_step in ("skin", "shop") and self.next_shop_phase not in (None, "exit_due"):
                self.next_shop_phase = "exit_due" if self._inside() else None
                self.next_shop_action_at = self._now + 0.8
            self._prepare_helper_return()

    def _reset_shop_quest(self):
        self.quest_shop_confirmed = False
        self.quest_shop_selection_started = False
        self.quest_shop_ui = 0
        self.quest_shop_open_requested = False
        self.next_shop_marker = None
        self.next_shop_entry = None
        self.next_shop_pickups.clear()
        self.next_shop_phase = None
        self.next_shop_attempts = 0
        self.next_shop_gps_requested = False
        self.next_shop_gps_attempts = 0

    def _on_quest_complete(self, *, already=False):
        # The vehicle quest has its own post-phase handler.  A reward is only
        # accepted for the quest that is currently being executed.  In
        # particular, the initial 20 000₽ gift never reaches this method.
        if self.post_phase == "questcar" or self.completed or self.failed:
            return
        step = self.chain_step
        if step not in ("bank", "skin", "shop"):
            return
        if not already and not self.quest_reward_pending:
            # Some servers omit the explicit "return to helper" goal.  Accept
            # the reward only after the corresponding helper interaction was
            # actually sent; never accept an arbitrary UI31 packet.
            helper_sent = self.bank_phase in ("reward_sent", "helper_ready")
            if not helper_sent:
                return
        if not already:
            self._send_json(31, {"c": 1})
        self.quest_reward_pending = False
        self.helper_return = False
        self._clear_navigation()
        self.bank_phase = None
        self.bank_phase_since = self._now
        self.bank_goal_active = False
        self.bank_scan = None
        self.bank_accept = None
        self.quest_helper_marker = None
        self.bank_helper_marker = None
        self.next_shop_phase = None
        self._quest_menu_pick = None
        if step == "bank":
            self.bank_done = True
            self.bank_phase = None
            self.chain_step = "skin"
            # The scheduled command is the only request for this quest.  The
            # flag prevents _tick_chain from sending a second /questskin.
            self.skin_requested = True
            self.next_shop = None
            self.status = "Банковский квест завершён; запускаем покупку скина"
            self._later(1.5, "local_command", "/questskin")
        elif step == "skin":
            self.skin_done = True
            self.chain_step = "shop"
            self.shop_requested = True
            self.quest_shop_kind = None
            self.next_shop = None
            self.next_shop_phase = None
            self.status = "Покупка скина завершена; запускаем магазин аксессуаров"
            self._later(1.5, "local_command", "/questshop")
        else:
            self.shop_done = True
            self.chain_step = "post"
            self.quest_shop_kind = None
            self.next_shop = None
            self.next_shop_phase = None
            self.post_phase = None
            self.status = "Начальные квесты завершены; собираем награды и кейсы"
            self._later(1.5, "local_command", "/rewardauto")
        self._note(self.status)

    def _prepare_helper_return(self):
        # If the bank/shop is still open, leave it first.  Some servers report
        # interior=1 while others only move Z above 1000, so use both signals.
        if self._inside():
            if self.chain_step == "bank":
                self.bank_phase = "exit"
                self.bank_phase_since = self._now
            elif self.chain_step in ("skin", "shop"):
                self.next_shop_phase = "exit_due"
                self.next_shop_action_at = self._now + 0.8
            return
        target = self.quest_helper_marker
        if target is None and not self.quest_reward_pending:
            target = self._nearest_helper(self._position())
        # A reward is bound to the fresh server marker (icon 0/type 85).
        # Walking to an arbitrary nearby NPC can claim the wrong quest.
        if target is not None:
            self.bank_phase = "to_helper"
            self._set_nav(target, "helper_reward")
        elif self.quest_reward_pending:
            self.bank_phase = "await_helper_marker"
            self.bank_phase_since = self._now

    def _request_bank_gps(self):
        if self.bank_gps_requested or self.bank_scan is not None:
            return
        position = self._position()
        if position is None:
            return
        self.bank_gps_requested = True
        self.bank_scan = {
            "origin": position, "entries": [], "cursor": 0, "results": [],
            "mode": "collect", "waiting_marker": False, "deadline": self._now + 10.0,
            "wait_retries": 0, "retry_at": 0.0,
        }
        self._quest_menu_pick = ("gps-bank-root", None, self._now + 10.0)
        self._send_command("/gps", 0.05)
        self.status = "Ищем ближайшее отделение банка через GPS"

    def _request_shop_gps(self, kind):
        if self.next_shop_gps_requested:
            return
        names = {
            "clothes": "найти ближайший магазин одежды",
            "accessories": "найти ближайший магазин аксессуаров",
        }
        self.next_shop_gps_requested = True
        self.next_shop_phase = "gps_sent"
        self.next_shop_action_at = self._now + 10.0
        self._gps_target_kind = kind
        self._quest_menu_pick = ("gps-nearest", names[kind], self._now + 10.0)
        self._send_command("/gps", 0.05)
        self.status = "Ищем ближайший магазин через GPS"

    def _request_parking_gps(self):
        if self.post_gps_requested or self._nav_target:
            return
        self.post_gps_requested = True
        self.parking_stage = "gps_sent"
        self.parking_due = self._now + 10.0
        self._gps_target_kind = "parking"
        self._quest_menu_pick = ("gps-nearest", "найти ближайшую парковку", self._now + 10.0)
        self._send_command("/gps", 0.05)
        self.status = "Ищем ближайшую парковку через GPS"

    def _pick_quest_menu(self, title, info):
        pending = self._quest_menu_pick
        if pending is None:
            return
        kind, number, deadline = pending
        if self._now > deadline:
            self._quest_menu_pick = None
            return
        plain_title = folded(title)
        if ((kind in ("quest", "quest-bank", "quest-next") and "квесты" not in plain_title)
                or (kind in ("gps", "gps-nearest", "gps-bank-root") and "gps" not in plain_title)
                or (kind == "gps-nearest-child" and "поиск ближайших мест" not in plain_title)
                or (kind in ("gps-bank-child", "gps-bank-auto-child") and "банки" not in plain_title)):
            return
        self._quest_menu_pick = None
        scan = self.bank_scan if kind == "gps-bank-auto-child" else None
        if scan is not None:
            if not scan["entries"]:
                for line in _rows(info):
                    numbered = _numbered_row(line)
                    if numbered and "банк" in folded(numbered[1]):
                        scan["entries"].append(numbered)
            if not scan["entries"] or scan["cursor"] >= len(scan["entries"]):
                self.bank_scan = None
                return
            number = scan["entries"][scan["cursor"]][0]
        for index, line in enumerate(_rows(info)):
            numbered = _numbered_row(line)
            if not numbered:
                continue
            selected, label = numbered
            low = folded(label)
            if ((kind == "gps-nearest" and "поиск ближайших мест" not in low)
                    or (kind == "gps-bank-root" and low != "банки")
                    or (kind == "gps-nearest-child" and str(number) not in low)
                    or (kind == "quest-bank" and "банковские услуги" not in low)
                    or (kind == "quest-next" and str(number) not in low)
                    or (kind in ("quest", "gps", "gps-bank-child", "gps-bank-auto-child") and selected != number)):
                continue
            if kind in ("quest", "quest-bank", "quest-next") and "выполнено" in low:
                self._already_completed(label)
                return
            if kind in ("quest", "quest-bank", "quest-next") and "недоступно" in low:
                return
            response = {"r": 1, "i": _row_label(line), "l": selected - 1}
            self._send_json(10, response, 0.15)
            if kind in ("quest-bank", "quest-next"):
                self.bank_accept = (2, self._now + 12.0)
            if kind == "gps-nearest":
                # Keep the requested place caption, not the root row number.
                # The child menu repeats the caption without its numeric prefix.
                self._quest_menu_pick = ("gps-nearest-child", number, deadline)
            elif kind == "gps-bank-root":
                next_deadline = self._now + 10.0
                if self.bank_scan is not None:
                    self._quest_menu_pick = ("gps-bank-auto-child", None, next_deadline)
                    self.bank_scan["deadline"] = next_deadline
                elif number is not None:
                    self._quest_menu_pick = ("gps-bank-child", number, next_deadline)
            elif kind in ("gps-nearest-child", "gps-bank-child", "gps-bank-auto-child"):
                if kind == "gps-nearest-child":
                    self._gps_waiting = True
                else:
                    if self.bank_scan is not None:
                        self.bank_scan["waiting_marker"] = True
                        self.bank_scan["deadline"] = self._now + 10.0
            self._note(f"GPS/квест: выбран пункт {selected}: {_row_label(line)[:100]}")
            return
        if scan is not None:
            self.bank_scan = None

    def _already_completed(self, label):
        low = folded(label)
        if self.post_phase == "questcar" and "приобрести первый автомобиль" in low:
            self.post_car_quest_done = True
            self.post_phase = "loot"
            self._send_command("/reward")
            return
        if "банковские услуги" in low and not self.bank_done:
            self._on_quest_complete(already=True)
        elif "покупка скина" in low and not self.skin_done:
            self._on_quest_complete(already=True)
        elif "шоппинг" in low and not self.shop_done:
            self._on_quest_complete(already=True)

    def _create_quest_bank_account(self, title, info):
        if self.bank_state is None:
            return
        title_key = folded(title)
        response = None
        if self.bank_state == "menu" and title_key == "банк":
            for index, line in enumerate(_rows(info)):
                if "открыть новый счет" in folded(line):
                    response = {"r": 1, "i": plain(line), "l": index}
                    self.bank_state = "name"
                    break
        elif self.bank_state == "name" and "создание счета" in title_key:
            self.bank_name = "".join(secrets.choice(string.ascii_letters + string.digits)
                                     for _ in range(4 + secrets.randbelow(3)))
            self.bank_pin = None
            response = {"r": 1, "i": self.bank_name, "l": -1}
            self.bank_state = "complete"
        elif self.bank_state == "complete" and "счет создан" in title_key:
            details = plain(info)
            name = re.search(r"с названием:\s*\"([A-Za-z0-9]+)\"", details)
            pin = re.search(r"PIN-код от счета:\s*([0-9]{4,8})", details)
            if name and pin and name.group(1) == self.bank_name:
                self.bank_pin = pin.group(1)
            else:
                self.fail("банк не подтвердил имя и PIN нового счёта")
                return
            response = {"r": 1, "i": "", "l": -1}
            self.bank_state = None
            self.bank_phase = "exit"
            self.bank_phase_since = self._now
        if response is not None:
            self._send_json(10, response, 0.15)
            self._note("Банк: ответ этапа отправлен")

    def _confirm_quest_shop(self, title, info):
        kind = self.quest_shop_kind
        if (self.quest_shop_confirmed or kind not in ("одежды", "аксессуаров")
                or f"магазин {kind}" not in folded(title)):
            return
        self._send_json(10, {"r": 1, "i": "", "l": -1}, 0.75)
        self.quest_shop_confirmed = True
        self._note("Магазин: подтверждение покупки отправлено")

    def _buy_quest_shop_ui(self):
        if self.quest_shop_ui != 181 or self.quest_shop_selection_started:
            return
        self.quest_shop_selection_started = True
        if self.quest_shop_kind == "аксессуаров":
            for _ in range(15):
                self._send_json(181, {"cmd": 1, "direct": 1}, 0.18)
            self._send_json(181, {"cmd": 2}, 0.69)
        else:
            self._send_json(181, {"cmd": 2})
        self._note("Магазин: покупка через UI181 запрошена")

    # ------------------------------------------------------------------
    # Navigation.  Live markers and pickups are preferred; fixed points are
    # only fallbacks for the first helper and the known bank interior.
    # ------------------------------------------------------------------
    def _position(self):
        value = self._snapshot.get("position")
        point = valid_point(value)
        if point is not None:
            return point
        if self.api is None:
            return None
        try:
            return valid_point(self.api.getbotposition())
        except Exception:
            return None

    def _interior(self):
        value = self._snapshot.get("interior")
        if value is not None:
            return value
        try:
            return self.api.getbotinterior()
        except Exception:
            return None

    def _inside(self):
        """Return whether the character is in a virtual interior.

        Black Russia interiors use coordinates around Z=1000; the numeric
        SA-MP interior ID is small and is not a reliable substitute.
        """
        interior = self._interior()
        position = self._position()
        return ((interior is not None and interior > 1000)
                or (position is not None and position[2] > 1000))

    def _sync_state(self):
        value = self._snapshot.get("sync")
        if value is not None:
            return value
        try:
            return self.api.getbotsyncstate()
        except Exception:
            return None

    def _nearest_helper(self, position=None):
        position = position or self._position()
        points = TUTORIAL_HELPER_POINTS if self.chain_step == "bank" else QUEST_HELPERS
        if position is None:
            return points[0]
        return min(points, key=lambda item: math.dist(position[:2], item[:2]))

    def _clear_navigation(self, stop=True):
        if stop and self.api is not None and self._nav_move is not None:
            try:
                self.api.StopMoveToCoord()
            except Exception:
                pass
        self._nav_target = None
        self._nav_kind = None
        self._nav_move = None
        self._nav_retry_at = 0.0
        self._nav_attempts = 0

    def _set_nav(self, target, kind):
        point = valid_point(target)
        if point is None:
            return False
        if self._nav_target == point and self._nav_kind == kind:
            return True
        self._clear_navigation()
        self._nav_target = point
        self._nav_kind = kind
        self.status = f"Движение к точке постсюжетного задания ({kind})"
        return True

    def _near(self, position, target):
        if position is None or target is None:
            return False
        xy = math.dist(position[:2], target[:2])
        if max(abs(position[2]), abs(target[2])) > 1000:
            return xy <= 1.5 and abs(position[2] - target[2]) <= 5.0
        return xy <= 1.5 and abs(position[2] - target[2]) <= 3.0

    def _tick_navigation(self):
        target = self._nav_target
        if target is None:
            return
        position = self._position()
        if position is None:
            self.status = "Постсюжетное задание: жду координаты персонажа"
            return
        if not self._near(position, target):
            try:
                moving = self.api.getbottargetposition() is not None
            except Exception:
                moving = self._nav_move is not None
            if not moving and self._now >= self._nav_retry_at:
                if self._nav_attempts >= 3:
                    self.fail("не удалось подтвердить движение к постсюжетной точке")
                    return
                self._nav_attempts += 1
                self._nav_retry_at = self._now + 4.0
                self._later(0.0, "move", target)
            return
        kind = self._nav_kind
        self._nav_target = None
        self._nav_kind = None
        self._nav_move = None
        self._nav_attempts = 0
        self._nav_arrived(kind, target)

    def _pickups(self):
        value = self._snapshot.get("pickups")
        if isinstance(value, dict):
            return value
        try:
            return self.api.getallpickups()
        except Exception:
            return {}

    def _choose_pickup(self, models, anchor, radius):
        anchor = valid_point(anchor)
        if anchor is None:
            return None
        candidates = []
        for pickup_id, row in self._pickups().items():
            if not isinstance(row, dict) or row.get("model_id") not in models:
                continue
            point = valid_point([row.get(key) for key in "xyz"])
            if point is None or abs(point[2] - anchor[2]) > 6:
                continue
            distance = math.dist(point[:2], anchor[:2])
            if distance <= radius:
                candidates.append((distance, int(pickup_id), point))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        # Do not guess when two indistinguishable entrances are equally close.
        if len(candidates) > 1 and abs(candidates[0][0] - candidates[1][0]) < 0.05:
            return None
        return candidates[0][1], candidates[0][2]

    def _select_shop_entry(self):
        anchor = self.next_shop_marker
        if anchor is None:
            return
        candidates = []
        for pickup_id, row in self._pickups().items():
            if not isinstance(row, dict):
                continue
            point = valid_point([row.get(key) for key in "xyz"])
            if point is None:
                continue
            distance = math.dist(point[:2], anchor[:2])
            model = row.get("model_id")
            if ((model == 19132 and distance <= 0.75)
                    or ((model == 1318 or int(pickup_id) in (963, 959)) and distance <= 8
                        and abs(point[2] - anchor[2]) <= 6)):
                candidates.append((distance, int(pickup_id), point))
        if len(candidates) == 1:
            _, pickup_id, point = candidates[0]
            self.next_shop_entry = (pickup_id, point)
            self.next_shop_pickups[int(pickup_id)] = point
            self.next_shop_phase = "to_pickup"
            self._set_nav(point, "shop_entry")
            return
        if len(candidates) > 1:
            self.next_shop_phase = "ambiguous_pickup"
            self.next_shop_action_at = self._now
            return
        if self.next_shop == "clothes":
            marker, point, pickup_id = CLOTHES_STORE_FALLBACK
            if math.dist(anchor[:2], marker[:2]) < 3:
                self.next_shop_entry = (pickup_id, point)
                self.next_shop_phase = "to_pickup"
                self._set_nav(point, "shop_entry")
                return
        self.next_shop_phase = "pickup_missing"
        self.next_shop_action_at = self._now

    def _select_parking_pickup(self):
        anchor = self.post_parking_marker
        if anchor is None:
            return False
        chosen = self._choose_pickup({19131}, anchor, 35)
        if chosen is None:
            return False
        pickup_id, point = chosen
        self.parking_pickup = pickup_id
        self.parking_stage = "to_pickup"
        self._set_nav(point, "parking_pickup")
        return True

    def _nav_arrived(self, kind, target=None):
        if kind == "helper_bank":
            self.bank_phase = "quest_helper_ready"
            self.bank_phase_since = self._now
            self.bank_helper_marker = target or self.bank_helper_marker
            return
        if kind == "helper_reward":
            self.bank_phase = "helper_ready"
            self.bank_phase_since = self._now
            self.bank_helper_marker = target or self.bank_helper_marker
            return
        if kind == "bank_marker":
            self.bank_phase = "to_bank_entry"
            fixed = BANK_PICKUPS.get(self.bank_number)
            if fixed is not None:
                point, entry_id, exit_id = fixed
                self.bank_entry_point, self.bank_entry_pickup = point, entry_id
                self.bank_exit_pickup = exit_id
                self.bank_pickups = (point, entry_id, exit_id)
                self._set_nav(point, "bank_entry")
                return
            chosen = self._choose_pickup({1318}, self.bank_marker or target, 12)
            if chosen is not None:
                pickup_id, point = chosen
                self.bank_entry_point, self.bank_entry_pickup = point, pickup_id
                self.bank_entry_seen = True
                self._set_nav(point, "bank_entry")
            else:
                self.bank_phase = "entry_ready"
                self.bank_phase_since = self._now
            return
        if kind == "bank_entry":
            self.bank_phase = "entry_ready"
            self.bank_phase_since = self._now
            self.bank_pickup_attempts = 0
            return
        if kind == "bank_exit":
            self.bank_phase = "exit_ready"
            self.bank_phase_since = self._now
            self.bank_pickup_attempts = 0
            return
        if kind == "shop_marker":
            self.next_shop_phase = "at_store"
            self.next_shop_action_at = self._now
            self._select_shop_entry()
            return
        if kind == "shop_entry":
            self.next_shop_phase = "entry_ready"
            self.next_shop_action_at = self._now
            self.next_shop_attempts = 0
            return
        if kind == "parking_marker":
            self.parking_stage = "find_pickup"
            self.parking_due = self._now + 1.0
            return
        if kind == "parking_pickup":
            self.parking_stage = "park_ready"
            self.parking_due = max(self._now + 0.8, self.post_next_load_at)
            return

    # ------------------------------------------------------------------
    # Per-phase tick logic for bank, shops and parking.
    # ------------------------------------------------------------------
    def _tick_helper_return(self):
        """Handle the shared return-to-helper phase for bank/skin/shop.

        The first three quests all finish at an NPC.  Keeping this phase in
        one place prevents the shop controller from getting stuck after a
        successful purchase.
        """
        if not self.quest_reward_pending:
            return False
        phase = self.bank_phase
        if phase in ("exit", "to_bank_exit", "exit_sent"):
            return False
        if phase == "await_helper_marker":
            if self.quest_helper_marker is not None and not self._nav_target:
                self._prepare_helper_return()
            return True
        if phase == "to_helper":
            return True
        if phase == "helper_ready":
            if self._now - self.bank_phase_since >= 1.5:
                self.bank_phase = "reward_sent"
                self.bank_phase_since = self._now
                self._later(0.0, "local_command", "/questhelper")
            return True
        if phase == "reward_sent":
            if self._now - self.bank_phase_since > 10:
                if (self.bank_reward_retry + 1 < len(TUTORIAL_HELPER_POINTS)
                        and self.bank_helper_marker):
                    dx, dy = ((0, 0), (1, 0), (0, -1), (-1, 0))[self.bank_reward_retry + 1]
                    marker = self.bank_helper_marker
                    self.bank_reward_retry += 1
                    self._set_nav((marker[0] + dx, marker[1] + dy, marker[2]), "helper_reward")
                    self.bank_phase = "to_helper"
                else:
                    self.fail("награда помощника не пришла после повторных подходов")
            return True
        if not self._nav_target and not self._inside():
            self._prepare_helper_return()
            return True
        return False

    def _tick_chain(self):
        if self._now < self._start_at:
            return
        if self._tick_helper_return():
            return
        if self.chain_step == "post":
            self._tick_parking()
            return
        if self.chain_step == "transfer":
            self._tick_transfer()
            return
        if self.chain_step == "bank":
            self._tick_bank()
        elif self.chain_step in ("skin", "shop"):
            self._tick_shop()
        if self._nav_target is None and not self.quest_reward_pending:
            if (self.chain_step == "bank" and not self.bank_done
                    and not self.bank_goal_active and self.bank_scan is None
                    and not self.bank_quest_requested and self.bank_phase in (None, "await_helper_marker")
                    and self._now >= self._start_at + 3.0):
                # The first helper is contacted before the bank-account goal
                # arrives.  Waiting for that goal here would deadlock the chain.
                self.bank_phase = "to_quest_helper"
                self._set_nav(self._nearest_helper(), "helper_bank")
            elif self.chain_step == "skin" and not self.skin_requested:
                self.skin_requested = True
                self._later(0.0, "local_command", "/questskin")
            elif self.chain_step == "shop" and not self.shop_requested:
                self.shop_requested = True
                self._later(0.0, "local_command", "/questshop")

    def _tick_bank_scan(self):
        scan = self.bank_scan
        if not scan:
            return
        if scan.get("retry_at") and self._now >= scan["retry_at"]:
            scan["retry_at"] = 0.0
            scan["deadline"] = self._now + 10.0
            self._quest_menu_pick = ("gps-bank-root", None, scan["deadline"])
            self._send_command("/gps", 0.05)
            return
        if scan.get("deadline") and self._now > scan["deadline"]:
            self.bank_scan = None
            self._quest_menu_pick = None
            self.fail("поиск банка: сервер не прислал метку или меню")

    def _tick_bank(self):
        now = self._now
        position = self._position()
        interior = self._interior()
        inside = ((interior is not None and interior > 1000)
                  or (position is not None and position[2] > 1000))
        phase = self.bank_phase
        if phase == "quest_helper_ready":
            if now - self.bank_phase_since >= 1.5 and not self.bank_quest_requested:
                self.bank_quest_requested = True
                self.bank_attempts += 1
                self.bank_phase = "quest_helper_sent"
                self.bank_phase_since = now
                self._later(0.0, "local_command", "/questbank")
            return
        if phase == "quest_helper_sent":
            if self.bank_goal_active:
                return
            if now - self.bank_phase_since > 10:
                if self.bank_attempts < len(TUTORIAL_HELPER_POINTS):
                    point = TUTORIAL_HELPER_POINTS[self.bank_attempts]
                    self.bank_quest_requested = False
                    self.bank_phase = "to_quest_helper"
                    self._set_nav(point, "helper_bank")
                else:
                    self.fail("меню банковского квеста не открылось у помощника")
            return
        if phase in ("to_bank_entry", "entry_ready"):
            if self._nav_target:
                return
            if phase == "to_bank_entry":
                self.bank_phase = "entry_ready"
                self.bank_phase_since = now
            if now - self.bank_phase_since < 0.8:
                return
            if self.bank_entry_pickup is None:
                fixed = BANK_PICKUPS.get(self.bank_number)
                if fixed is not None:
                    point, pickup_id, exit_id = fixed
                    self.bank_entry_point, self.bank_entry_pickup = point, pickup_id
                    self.bank_exit_pickup = exit_id
                else:
                    chosen = self._choose_pickup({1318}, self.bank_marker, 12)
                    if chosen is not None:
                        pickup_id, point = chosen
                        self.bank_entry_point, self.bank_entry_pickup = point, pickup_id
                        self.bank_entry_seen = True
                if self.bank_entry_pickup is None:
                    if now - self.bank_phase_since > 10:
                        self.fail("у ближайшего банка не найден однозначный входной пикап")
                    return
                self._set_nav(self.bank_entry_point, "bank_entry")
                self.bank_phase = "to_bank_entry"
                return
            self._later(0.0, "pickup", self.bank_entry_pickup)
            self.bank_pickup_attempts += 1
            self.bank_phase = "enter_sent"
            self.bank_phase_since = now
            return
        if phase == "enter_sent":
            if inside or self._near(position, BANK_INTERIOR):
                self.bank_phase = "bank_open_due"
                self.bank_phase_since = now
                self.bank_open_attempts = 0
                self.bank_pickup_attempts = 0
            elif now - self.bank_phase_since > 10:
                if self.bank_pickup_attempts < 2:
                    self.bank_pickup_attempts += 1
                    self.bank_phase = "to_bank_entry"
                    self.bank_phase_since = now
                    self._set_nav(self.bank_entry_point or self.bank_marker, "bank_entry"
                                  if self.bank_entry_point else "bank_marker")
                else:
                    self.fail("сервер не подтвердил вход в банк")
            return
        if phase == "bank_open_due":
            if now - self.bank_phase_since >= 1.5 and self.bank_open_attempts < 2:
                self.bank_open_attempts += 1
                self.bank_phase = "in_bank"
                self.bank_phase_since = now
                self._later(0.0, "local_command", "/bank")
            elif self.bank_open_attempts >= 2 and now - self.bank_phase_since > 4:
                self.fail("банк не разрешил открыть меню после двух попыток")
            return
        if phase in ("in_bank", "bank_dialog"):
            if now - self.bank_phase_since > 4:
                if self.bank_open_attempts < 2:
                    self.bank_phase = "bank_open_due"
                    self.bank_phase_since = now
                else:
                    self.fail("меню банка не пришло после двух попыток")
            return
        if phase in ("exit", "to_bank_exit"):
            if inside:
                self.bank_phase = "to_bank_exit"
                target = self.bank_exit_point or BANK_EXIT
                self._set_nav(target, "bank_exit")
            else:
                self.bank_phase = "await_helper_marker"
                if self.quest_reward_pending:
                    self._prepare_helper_return()
            return
        if phase == "exit_ready":
            if now - self.bank_phase_since < 0.8:
                return
            if self.bank_exit_pickup is None:
                chosen = self._choose_pickup({1318}, self.bank_exit_target, 12)
                if chosen is not None:
                    self.bank_exit_pickup, self.bank_exit_point = chosen
                elif self.bank_number in BANK_PICKUPS:
                    self.bank_exit_pickup = BANK_PICKUPS[self.bank_number][2]
                elif now - self.bank_phase_since > 10:
                    self.fail("у выхода из банка не найден однозначный пикап")
                    return
                else:
                    # Pickups are streamed asynchronously.  Give the server a
                    # few seconds to publish the exit instead of failing on
                    # the first tick after entering the interior.
                    return
            self._later(0.0, "pickup", self.bank_exit_pickup)
            self.bank_pickup_attempts += 1
            self.bank_phase = "exit_sent"
            self.bank_phase_since = now
            return
        if phase == "exit_sent":
            if not inside:
                self.bank_phase = "await_helper_marker"
                if self.quest_reward_pending:
                    self._prepare_helper_return()
            elif now - self.bank_phase_since > 10:
                if self.bank_pickup_attempts < 2:
                    self.bank_pickup_attempts += 1
                    self.bank_phase = "exit"
                else:
                    self.fail("сервер не подтвердил выход из банка")
            return
        if self.quest_reward_pending and not self._nav_target and not inside:
            self._prepare_helper_return()

    def _tick_shop(self):
        now = self._now
        position = self._position()
        interior = self._interior()
        inside = ((interior is not None and interior > 1000)
                  or (position is not None and position[2] > 1000))
        phase = self.next_shop_phase
        if phase == "gps_due":
            if now >= self.next_shop_action_at:
                self.next_shop_gps_requested = False
                self._request_shop_gps(self.next_shop or "clothes")
                self.next_shop_gps_attempts += 1
                self.next_shop_phase = "gps_sent"
                self.next_shop_action_at = now + 10.0
            return
        if phase in ("gps_sent", "await_marker") and now >= self.next_shop_action_at:
            if self.next_shop_gps_attempts < 2:
                self.next_shop_phase = "gps_due"
                self.next_shop_action_at = now + 2.0
            else:
                self.fail("GPS магазина не прислал метку после повтора")
            return
        if phase in ("at_store", "pickup_missing", "ambiguous_pickup"):
            self._select_shop_entry()
            if self.next_shop_phase in ("at_store", "pickup_missing", "ambiguous_pickup"):
                if now - self.next_shop_action_at >= 5:
                    self.fail("входной пикап магазина отсутствует или неоднозначен")
            return
        if phase == "entry_ready":
            if now - self.next_shop_action_at < 0.8:
                return
            if self.next_shop_entry is None:
                self._select_shop_entry()
                return
            pickup_id, _ = self.next_shop_entry
            self._later(0.0, "pickup", pickup_id)
            self.next_shop_attempts += 1
            self.next_shop_phase = "enter_sent"
            self.next_shop_action_at = now
            return
        if phase == "enter_sent":
            if inside:
                self.next_shop_phase = "buy_due"
                self.next_shop_action_at = now + 0.8
                self.next_shop_attempts = 0
            elif now - self.next_shop_action_at > 10:
                if self.next_shop_attempts < 2:
                    self.next_shop_attempts += 1
                    self.next_shop_phase = "to_store"
                    self._set_nav(self.next_shop_marker or CLOTHES_STORE_FALLBACK[0], "shop_marker")
                else:
                    self.fail("сервер не подтвердил вход в магазин")
            return
        if self.quest_shop_confirmed and phase in ("buy_due", "accessory_selecting", "purchase_wait"):
            self.next_shop_phase = "purchase_wait"
            self.next_shop_action_at = now + 0.5
            return
        if phase == "buy_due" and now >= self.next_shop_action_at:
            if self.quest_shop_selection_started:
                self.next_shop_phase = "accessory_selecting" if self.next_shop == "accessories" else "purchase_wait"
                self.next_shop_action_at = now + 10.0
            elif self.next_shop_attempts < 8:
                self.next_shop_attempts += 1
                self.next_shop_action_at = now + 1.5
                self._later(0.0, "local_command", "/questbuy")
            else:
                self.fail("покупка не подтвердилась после восьми попыток")
            return
        if phase in ("accessory_selecting", "purchase_wait") and now >= self.next_shop_action_at:
            if self.quest_shop_confirmed:
                # The server confirmed the purchase; the following goal is
                # allowed to arrive later without turning it into a failure.
                self.next_shop_action_at = now + 1.0
            else:
                self.fail("покупка не подтвердилась сервером за 10 секунд")
            return
        if self.quest_reward_pending and inside:
            self.next_shop_phase = "exit_due"
            self.next_shop_action_at = now + 0.8
        if self.next_shop_phase == "exit_due":
            if not inside:
                self.next_shop_phase = None
                self._prepare_helper_return()
            elif now >= self.next_shop_action_at and self.next_shop_attempts < 8:
                self.next_shop_attempts += 1
                self.next_shop_action_at = now + 1.5
                self._later(0.0, "local_command", "/questexit")
            elif self.next_shop_attempts >= 8:
                self.fail("выход из магазина не подтвердился")
            return
        if self.quest_reward_pending and not inside and not self._nav_target:
            self._prepare_helper_return()

    def _tick_parking(self):
        if not self.post_cars or (self.post_phase != "parking" and self.parking_stage != "park_sent"):
            return
        now = self._now
        stage = self.parking_stage
        if stage is None:
            self.parking_stage = "gps_due"
            self.parking_due = now + 0.5
            self.parking_attempts = 0
            self.parking_retry_count = 0
            return
        if stage == "gps_due":
            if now >= self.parking_due:
                self.post_gps_requested = False
                self._request_parking_gps()
                self.parking_attempts += 1
                self.parking_stage = "gps_sent"
                self.parking_due = now + 10.0
            return
        if stage in ("gps_sent", "await_marker") and now >= self.parking_due:
            if self.parking_attempts < 2:
                self.parking_stage = "gps_due"
                self.parking_due = now + 2.0
            else:
                self.fail("GPS не прислал метку ближайшей парковки после повтора")
            return
        if stage == "find_pickup" and now >= self.parking_due:
            if self._select_parking_pickup():
                return
            if self.parking_retry_count < 3:
                self.parking_retry_count += 1
                self.parking_due = now + 2.0
            else:
                self.fail("у GPS-парковки не найден входной пикап")
            return
        if stage == "park_ready" and now >= self.parking_due and self.parking_pickup is not None:
            if self.parking_retry_count >= 3:
                self.fail("сервер отказал в загрузке после трёх повторов")
                return
            self._later(0.0, "local_command", f"/parkload {self.parking_pickup}")
            self.parking_stage = "park_sent"
            self.parking_due = now + 32.0
            return
        if stage == "park_sent" and now >= self.parking_due:
            if not self.post_sale_retries and self.parking_pickup is not None:
                self.post_sale_retries = 1
                self._later(0.0, "local_command", f"/parkretry {self.parking_pickup}")
                self.parking_due = now + 32.0
            else:
                self.fail("парковка или продажа не подтвердились после повторов")

    def _tick_transfer(self):
        if self.transfer_state in (None, "done", "error"):
            if self.transfer_state == "done":
                self._complete("Все постсюжетные квесты и перевод завершены")
            return
        if self.transfer_state == "bank" and not self._nav_target:
            interior = self._interior()
            if interior:
                self._set_nav(BANK_EXIT, "bank_exit")
            else:
                self._set_nav(self.bank_marker or self._nearest_helper(), "transfer_bank")
        if self.transfer_due and self._now > self.transfer_due:
            self.transfer_state = "error"
            self.fail("банк не ответил на шаг перевода")

    # ------------------------------------------------------------------
    # Local commands implemented by the ZIP relay (not sent to the server).
    # ------------------------------------------------------------------
    def handle_command(self, text):
        command = str(text or "").strip()
        low = command.casefold()
        if low == "/questchain":
            self.phase = "starting"
            self.status = "Постсюжетная цепочка включена"
            return True
        if low == "/rewardauto":
            self.chain_step = "post"
            self.post_phase = "loot"
            self.post_rewards.clear()
            self.post_pending = None
            self.post_cars.clear()
            self.post_case_count = self.post_case_opened = 0
            self.post_bonus_pending = False
            self.post_cases_checked = False
            self.post_final_case_checked = False
            self.post_need_loot = False
            self.post_open_wait = None
            self.post_claim_retries = 0
            self.post_car_quest_done = False
            self._send_command("/reward")
            self.status = "Собираем награды и открываем кейсы"
            return True
        if low.startswith(("/parkload ", "/parkretry ")):
            parts = command.split()
            retry = parts[0].casefold() == "/parkretry"
            allowed = ((self.post_phase in ("parking_menu", "parking_option", "load_wait", "sell_wait", "sell_confirm")
                        and self.post_cars and self.post_parking_car == self.post_cars[0]) if retry
                       else self.post_phase == "parking" and not retry)
            if not allowed or len(parts) != 2 or not parts[1].isdigit() or not self.post_cars:
                self._note("Загрузка с парковки отклонена: нет машины или ID")
                return False
            self.post_parking_car = self.post_cars[0]
            self.post_phase = "parking_menu"
            self._later(0.0, "pickup", int(parts[1]))
            return True
        if low in ("/questskin", "/questshop"):
            wanted = "покупка скина" if low == "/questskin" else "шоппинг"
            if low == "/questskin":
                self.skin_requested = True
            else:
                self.shop_requested = True
            self._quest_menu_pick = ("quest-next", wanted, self._now + 10.0)
            self._send_command("/quest")
            return True
        if low == "/questbank":
            if self._sync_state() != "onfoot" or self.bank_done:
                return False
            # Arm the menu parser before sending the interaction.  The server
            # can answer synchronously in a test double or on a fast network.
            self._quest_menu_pick = ("quest-bank", None, self._now + 10.0)
            self.bank_phase = "quest_helper_sent"
            self.bank_phase_since = self._now
            self.bank_quest_requested = True
            self._later(0.0, "interact", 18, "interact")
            return True
        if low == "/questhelper":
            marker = self.quest_helper_marker
            position = self._position()
            if (not self.quest_reward_pending or marker is None or position is None
                    or self._sync_state() != "onfoot" or math.dist(position[:2], marker[:2]) > 12):
                return False
            self._later(0.0, "interact", 18, "interact")
            return True
        if low in ("/questbuy", "/questexit"):
            return self._shop_command(low)
        if low in ("/gpsbankauto", "/gpsbankready"):
            self.bank_gps_requested = False
            self.bank_scan = None
            self._request_bank_gps()
            return True
        if low.startswith("/gpsnearest"):
            parts = low.split()
            names = {
                "одежда": "clothes", "clothes": "clothes",
                "аксессуары": "accessories", "accessories": "accessories",
                "парковка": "parking", "parking": "parking",
            }
            if len(parts) != 2 or parts[1] not in names:
                return False
            kind = names[parts[1]]
            if kind == "parking":
                self.post_gps_requested = False
                self._request_parking_gps()
            else:
                self.next_shop_gps_requested = False
                self._request_shop_gps(kind)
            return True
        if low in SERVER_COMMANDS:
            self._send_command(low)
            return True
        self._note("Неизвестная локальная посткоманда: " + command[:80])
        return False

    def _shop_command(self, command):
        position = self._position()
        # The ZIP uses the interior's virtual Z coordinate (>=1000), not the
        # small SA-MP interior ID.  Checking the ID alone would reject every
        # real shop entrance.
        if self.quest_shop_kind is None or position is None or position[2] < 1000:
            return False
        if self._sync_state() != "onfoot":
            return False
        if command == "/questbuy" and (self.quest_shop_selection_started or self.quest_shop_confirmed):
            return False
        if command == "/questbuy" and self.quest_shop_ui == 181:
            self._buy_quest_shop_ui()
            return True
        if command == "/questexit" and self.quest_shop_ui == 181:
            self._send_json(181, {"c": 1})
            self.quest_shop_ui = 0
            return True
        if command == "/questbuy" and self.quest_shop_ui == 112 and not self.quest_shop_open_requested:
            self.quest_shop_open_requested = True
            self._later(0.0, "pickup", 959 if self.quest_shop_kind == "одежды" else 955)
            return True
        if command == "/questbuy" and self.quest_shop_open_requested:
            return False
        item = 764 if command == "/questbuy" else 765
        if item not in self._textdraws:
            return False
        if command == "/questbuy" and self.quest_shop_kind == "аксессуаров":
            if 773 not in self._textdraws:
                return False
            self.quest_shop_selection_started = True
            for index in range(13):
                self._later(0.18 if index == 0 else (1.8 if index == 12 else 0.16), "click", 773)
            self._later(0.58, "click", 764)
            return True
        self._later(0.0, "click", item)
        return True

    # ------------------------------------------------------------------
    # Post reward / case / vehicle state machine (adapted from relay.py).
    # ------------------------------------------------------------------
    def _post_send_ui(self, screen, data, delay=0.15):
        self._later(delay, "ui", int(screen), data)

    def _post_send_command(self, command, delay=0.35, retry=0):
        now = self._now
        if command == "/sellcar":
            delay = max(delay, 0.15)
        else:
            delay = max(delay, self.post_command_next_at - now)
            self.post_command_next_at = now + delay + 5.0
        if command in ("/reward", "/casedonate"):
            self.post_open_wait = (command, now + delay + 8.0, retry)
        self._later(delay, "command", command)
        self._note("Посткоманда: " + command)

    def _post_watchdog(self, now):
        wait = self.post_open_wait
        if wait and now >= wait[1]:
            command, _, retries = wait
            if self.post_phase not in (("loot", "final_loot") if command == "/reward" else ("case",)) and not (
                    command == "/casedonate" and self.post_phase == "final_cash_open"):
                self.post_open_wait = None
            elif retries == 0:
                self._post_send_command(command, retry=1)
            else:
                self.post_open_wait = None
                if self.post_phase == "final_cash_open":
                    self.fail("сервер не подтвердил итоговый баланс")
                else:
                    self.post_phase = "error"
                    self.fail("сервер не ответил на открытие интерфейса")
        if (self.post_phase in ("loot", "final_loot") and self.post_pending is not None
                and now - self.post_pending_since > 8):
            if self.post_claim_retries:
                self.post_phase = "error"
                self.fail("награда не подтвердилась после перепроверки")
            else:
                self.post_claim_retries = 1
                self.post_pending = None
                self.post_rewards.clear()
                self._post_send_ui(74, {"c": 1})
                self._post_send_command("/reward", delay=2.5)
        if self.post_phase in ("cash_wait", "final_cash_wait") and now - self.post_cash_since > 10:
            if self.post_phase == "final_cash_wait":
                self.fail("сервер не подтвердил итоговый баланс")
            else:
                self._post_after_cash(False)
        if self.post_phase == "parking" and self.post_cars and not self._nav_target and not self.post_gps_requested:
            self._request_parking_gps()

    def _post_next_reward(self):
        if self.post_pending is not None:
            return
        candidates = [(item_id, item) for item_id, item in self.post_rewards.items()
                      if item.get("td") != 5 or (not self.post_cars
                          and str(item.get("n", "")).strip().casefold() != "moto mxv")]
        if candidates:
            priority = {2: 0, 1: 1, 3: 2, 4: 3, 5: 4}
            item_id, item = min(candidates, key=lambda pair: priority.get(pair[1].get("td"), 9))
            self.post_pending = item_id
            self.post_pending_since = self._now
            self._post_send_ui(74, {"t": 4, "id": item_id, "s": 1})
            return
        self._post_send_ui(74, {"c": 1})
        if self.post_phase == "final_loot":
            if not self.post_final_case_checked:
                self.post_final_case_checked = True
                self.post_phase = "case"
                self._post_send_command("/casedonate", delay=2.5)
                return
            self.post_phase = "final_cash_open"
            self._post_send_command("/casedonate", delay=1.0)
            return
        if self.post_cars and not self.post_car_quest_done:
            self.post_phase = "questcar"
            self._quest_menu_pick = ("quest-next", "приобрести первый автомобиль", self._now + 12.0)
            self._post_send_command("/quest")
            return
        if self.post_cases_checked:
            self._post_after_cash(True)
            return
        self.post_phase = "case"
        self._post_send_command("/casedonate")

    def _post_finish_cases(self):
        self.post_cases_checked = True
        self.post_phase = "cash_wait"
        self.post_cash_since = self._now
        self.post_cash_ui73_closed = False
        self._post_send_ui(73, {"d": 1, "t": 4}, delay=0.9)

    def _post_after_cash(self, received):
        if not received and not self.post_cash_ui73_closed:
            self._post_send_ui(73, {"t": 6})
        if self.post_need_loot:
            self.post_need_loot = False
            self.post_phase = "loot"
            self._post_send_command("/reward", delay=1.5)
            return
        if not self.post_cars:
            if self.post_car_quest_done:
                self.post_phase = "final_loot"
                self._post_send_command("/reward", delay=1.0)
            else:
                self.post_phase = "final_cash_open"
                self._post_send_command("/casedonate")
            return
        self.post_phase = "parking"
        self.post_gps_requested = False
        self.parking_stage = None
        self.parking_pickup = None
        self.parking_retry_count = 0
        self.post_sale_retries = 0
        self._note("Готовы автомобили для продажи: " + str(len(self.post_cars)))

    def _post_finish_chain(self, *, acknowledged=False):
        if not acknowledged:
            # A timeout or a locally sent command is not proof that the last
            # server operation finished.  Never turn such a path into success.
            self.fail("итоговая операция не подтверждена сервером")
            return
        if self.post_phase in ("done", "no_car") or self.completed:
            return
        self.post_phase = "done" if self.post_car_quest_done else "no_car"
        destination = str(__import__("os").environ.get("RAWT_BANK_DESTINATION", ""))
        if self.post_car_quest_done and destination:
            if (not re.fullmatch(r"[0-9]{1,8}", destination)
                    or not isinstance(self.post_balance, int) or not self.bank_pin):
                self.transfer_state = "error"
                self.fail("для перевода неизвестны получатель, наличные или PIN")
                return
            if self.post_balance < 100:
                self.transfer_state = "done"
            elif self.post_balance > 10_000_000:
                self.transfer_state = "error"
                self.fail("пополнение свыше лимита 10 млн требует отдельной операции")
                return
            else:
                self.transfer_state = "bank"
                self.transfer_cash = self.post_balance
                self.transfer_due = 0.0
                self.chain_step = "transfer"
                self.status = "Цепочка наград завершена; выполняем банковский перевод"
                return
        self._complete("Все доступные машины проданы; постсюжетная цепочка завершена"
                       if self.post_car_quest_done else
                       "Кейсы закончились; подходящего автомобиля нет, цепочка завершена")

    def _post_confirm_load(self):
        if self.post_phase != "load_wait":
            return
        self.post_phase = "sell_wait"
        self.post_next_load_at = self._now + 21.0
        self._post_send_command("/sellcar", delay=2.0)

    def _post_confirm_sale(self, message):
        if self.post_phase != "sell_confirm" or not self.post_parking_car:
            return
        chat_sale = re.search(r"Вы продали личное транспортное средство: '([^']+)' за (\d+) рублей", str(message))
        if chat_sale:
            if chat_sale.group(1).casefold() != self.post_parking_car.casefold():
                return
            self.post_balance = None
        elif not ("Вы получили" in str(message) and "рублей" in str(message)):
            return
        car = self.post_parking_car
        if car in self.post_cars:
            self.post_cars.remove(car)
        self.post_parking_car = None
        self.post_phase = "loot"
        self.parking_stage = None
        self.parking_pickup = None
        self.post_sale_retries = 0
        self.post_reward_after_sale = True
        self.post_reward_retry = False
        self.post_gps_requested = False
        self._post_send_command("/reward", delay=2.5)

    def _post_ui(self, screen, data):
        phase = self.post_phase
        if screen == 73 and phase in ("cash_wait", "final_cash_wait") and data.get("c") == 1:
            self.post_cash_ui73_closed = True
            return
        if screen == 127 and phase in ("cash_wait", "final_cash_wait") and data.get("o") == 1:
            self._post_send_ui(127, {"c": 1}, delay=1.8)
            if phase == "final_cash_wait":
                self._post_finish_chain(acknowledged=True)
            else:
                self._post_after_cash(True)
            return
        if screen == 73 and phase == "final_cash_open" and data.get("o") == 1:
            self.post_open_wait = None
            self.post_phase = "final_cash_wait"
            self.post_cash_since = self._now
            self.post_cash_ui73_closed = False
            self._post_send_ui(73, {"d": 1, "t": 4}, delay=0.9)
            return
        if screen == 13:
            message = str(data.get("i", ""))
            if phase in ("parking_menu", "parking_option", "load_wait") and (
                    "подождите" in message.lower() or "не флудите" in message.lower()):
                self.post_phase = "parking"
                self.post_gps_requested = False
                if self.parking_stage == "park_sent" and self.parking_retry_count < 3:
                    self.parking_retry_count += 1
                    self.parking_stage = "park_ready"
                    self.parking_due = self._now + 5.0
                return
            change = re.search(r"Вы (получили|потратили) (\d+) рублей", message)
            if change:
                delta = int(change.group(2)) * (1 if change.group(1) == "получили" else -1)
                self.post_balance_delta += delta
                if self.post_balance is not None:
                    self.post_balance += delta
            if message == "Интерфейс уже открыт." and (self.post_reward_after_sale or phase == "final_loot"):
                if not self.post_reward_retry:
                    self.post_reward_retry = True
                    self._post_send_command("/reward", delay=2.5)
                else:
                    self.post_phase = "error"
                    self.fail("/reward отклонён после продажи дважды")
                return
        if phase == "load_wait" and screen == 13 and "Вы потратили" in str(data.get("i", "")) and "рублей" in str(data.get("i", "")):
            self._post_confirm_load()
            return
        if screen == 13 and phase == "sell_confirm":
            self._post_confirm_sale(str(data.get("i", "")))
            return
        if phase is None or phase in ("no_car", "parking", "parking_menu", "parking_option", "sell_wait", "sell_confirm"):
            return
        if screen == 74 and phase in ("loot", "final_loot"):
            if data.get("o") == 1 and isinstance(data.get("pr"), list):
                self.post_open_wait = None
                self.post_reward_after_sale = False
                self.post_rewards = {
                    item["id"]: item for item in data["pr"]
                    if isinstance(item, dict) and isinstance(item.get("id"), int)
                    and item.get("st") == 1 and item.get("td") in ((1, 2, 3) if phase == "final_loot" else (1, 2, 3, 4, 5))
                }
                self._post_next_reward()
            elif data.get("t") == 4 and data.get("id") == self.post_pending:
                item = self.post_rewards.pop(self.post_pending, {})
                if data.get("s") != 1:
                    self.post_phase = "error"
                    self.fail("сервер отклонил получение награды")
                    return
                if item.get("td") == 5 and item.get("n"):
                    self.post_cars.append(item["n"])
                elif item.get("td") == 4:
                    self.post_cases_checked = False
                self.post_pending = None
                self.post_claim_retries = 0
                self._post_next_reward()
            return
        if screen == 73 and phase == "case":
            self.post_open_wait = None
            if isinstance(data.get("cc"), list):
                self.post_case_count = sum(max(0, int(item.get("cot", 0))) for item in data["cc"]
                                            if isinstance(item, dict) and item.get("id") == 2)
            if data.get("t") == 7 and self.post_bonus_pending:
                self.post_bonus_pending = False
                if data.get("s") != 1:
                    self.post_phase = "error"
                    self.fail("сервер отклонил бонусный кейс")
                else:
                    self.post_need_loot = True
                    if self.post_case_count:
                        self._post_send_ui(73, {"cs": 2, "t": 1}, delay=0.8)
                    else:
                        self._post_finish_cases()
                return
            bonus_ready = (data.get("bcc", 0) >= 5 and isinstance(data.get("cb"), list)
                           and any(item.get("id") == 5 and item.get("state") == 2
                                   for item in data["cb"] if isinstance(item, dict)))
            if bonus_ready and not self.post_bonus_pending and (data.get("o") == 1 or data.get("t") in (1, 3)):
                self.post_bonus_pending = True
                if data.get("t") == 3:
                    self.post_need_loot = True
                self._post_send_ui(73, {"b": 5, "t": 7}, delay=0.8)
                return
            if data.get("o") == 1:
                if self.post_case_count:
                    self._post_send_ui(73, {"cs": 2, "t": 1})
                else:
                    self._post_finish_cases()
            elif data.get("t") == 1:
                self._post_send_ui(73, {"cs": 2, "t": 2, "type": 1})
            elif data.get("t") == 2 and data.get("s") == 1 and isinstance(data.get("pr"), list):
                prizes = data["pr"]
                if not prizes or self.post_case_opened >= 50:
                    self.post_phase = "error"
                    self.fail("результат кейса пуст или достигнут лимит 50")
                else:
                    self.post_case_opened += 1
                    self._post_send_ui(73, {"bt1": prizes, "t": 3}, delay=5.0)
            elif data.get("t") == 3 and isinstance(data.get("cc"), list):
                self.post_need_loot = True
                if self.post_case_count:
                    self._post_send_ui(73, {"cs": 2, "t": 2, "type": 1}, delay=0.8)
                else:
                    self._post_finish_cases()
            return
        if screen == 31 and phase == "questcar" and data.get("h") == "Задание выполнено":
            self.post_car_quest_done = True
            self.post_phase = "loot"
            self.post_rewards.clear()
            self.post_pending = None
            self._post_send_ui(31, {"c": 1})
            self._post_send_command("/reward")

    def _post_dialog(self, title, info):
        phase = self.post_phase
        if phase not in ("parking_menu", "parking_option", "sell_wait"):
            return
        plain_title = folded(title)
        plain_info = str(info or "")
        response = None
        if phase == "parking_menu" and "управление транспортом" in plain_title:
            matches = [(index, _row_label(line)) for index, line in enumerate(_rows(plain_info))
                       if self.post_parking_car and self.post_parking_car.casefold() in folded(line)]
            if not matches:
                self.post_phase = "error"
                self.fail("машина не найдена на парковке")
                return
            index, label = matches[0]
            response = {"r": 1, "i": label, "l": index - 1}
            self.post_phase = "parking_option"
        elif phase == "parking_option" and "загрузить транспорт на этой парковке" in plain_info.lower():
            for index, line in enumerate(_rows(plain_info)):
                label = plain(line)
                if "загрузить транспорт на этой парковке" in label.lower():
                    response = {"r": 1, "i": label, "l": index}
                    self.post_phase = "load_wait"
                    break
        elif phase == "sell_wait" and "продажа транспорта" in plain_title:
            if self.post_parking_car and self.post_parking_car.casefold() not in folded(plain_info):
                self.post_phase = "error"
                self.fail("подтверждение продажи не совпало с загруженной машиной")
                return
            response = {"r": 1, "i": "", "l": -1}
            self.post_phase = "sell_confirm"
        if response is not None:
            self._post_send_ui(10, response, delay=1.0 if phase == "sell_wait" else 0.15)

    # ------------------------------------------------------------------
    # Optional bank transfer from the ZIP.  It is inactive unless the
    # RAWT_BANK_DESTINATION environment variable is explicitly supplied.
    # ------------------------------------------------------------------
    def _transfer_dialog(self, title, info):
        state = self.transfer_state
        if state in (None, "done", "error"):
            return
        plain_title = folded(title)
        plain_info = plain(info)
        destination = str(__import__("os").environ.get("RAWT_BANK_DESTINATION", ""))
        response = None
        next_state = None

        def row_containing(needle):
            for index, line in enumerate(_rows(info)):
                label = _row_label(line)
                if needle in folded(label):
                    return {"r": 1, "i": label, "l": index}
            return None

        if state == "bank" and plain_title == "банк":
            response, next_state = row_containing("мои счета"), "accounts"
        elif state == "accounts" and plain_title == "ваши счета":
            for index, line in enumerate(_rows(plain_info)):
                match = re.search(r"^\s*" + re.escape(self.bank_name or "") + r"\s*-\s*№\s*(\d{1,8})\s*$", line)
                if match:
                    self.transfer_source = match.group(1)
                    response = {"r": 1, "i": line.strip(), "l": index}
                    next_state = "pin"
                    break
            if self.transfer_source == destination:
                self.transfer_state = "error"
                self.fail("счёт получателя совпадает со счётом отправителя")
                return
        elif state == "pin" and "авторизация" in plain_title and "pin-код" in plain_info.casefold():
            response, next_state = {"r": 1, "i": self.bank_pin, "l": -1}, "operations_deposit"
        elif state == "operations_deposit" and "операции" in plain_title:
            response, next_state = row_containing("положить денежные средства на счет"), "deposit"
        elif state == "deposit" and "положить средства" in plain_title:
            response, next_state = {"r": 1, "i": str(self.transfer_cash), "l": -1}, "deposit_result"
        elif state == "deposit_result" and "операция выполнена" in plain_title:
            if (self.transfer_source not in plain_info
                    or not re.search(r"Вы положили на счет:\s*" + str(self.transfer_cash), plain_info)):
                self.transfer_state = "error"
                self.fail("пополнение не подтверждено сервером")
                return
            response, next_state = {"r": 1, "i": "", "l": -1}, "operations_info"
        elif state == "operations_info" and "операции" in plain_title:
            response, next_state = row_containing("информация о банковском счете"), "info"
        elif state == "info" and "информация" in plain_title:
            match = re.search(r"Состояние счета:\s*([\d ]+)\s*руб", plain_info)
            if not match:
                self.transfer_state = "error"
                self.fail("банк не сообщил доступный баланс")
                return
            self.transfer_amount = int(match.group(1).replace(" ", ""))
            if not 100 <= self.transfer_amount <= 10_000_000:
                self.transfer_state = "error"
                self.fail("неподходящий баланс счёта")
                return
            response, next_state = {"r": 1, "i": "", "l": -1}, "operations_transfer"
        elif state == "operations_transfer" and "операции" in plain_title:
            response, next_state = row_containing("перевести денежные средства на другой счет"), "recipient"
        elif state == "recipient" and "перевод средств" in plain_title and "номер счета" in plain_info.casefold():
            response, next_state = {"r": 1, "i": destination, "l": -1}, "amount"
        elif state == "amount" and "перевод средств" in plain_title:
            match = re.search(r"Номер счета получателя:\s*(\d{1,8})", plain_info)
            if not match or match.group(1) != destination or "Имя получателя:" not in plain_info:
                self.transfer_state = "error"
                self.fail("сервер показал другой счёт получателя")
                return
            response, next_state = {"r": 1, "i": str(self.transfer_amount), "l": -1}, "result"
        elif state == "result" and "операция выполнена" in plain_title:
            match = re.search(r"Номер счета получателя:\s*(\d{1,8})", plain_info)
            if match and match.group(1) == destination and "успешно перевели" in plain_info:
                self.transfer_state = "done"
                self.transfer_due = 0.0
                self._complete("Банковский перевод подтверждён; постсюжетная цепочка завершена")
            else:
                self.transfer_state = "error"
                self.fail("итоговый ответ сервера не подтвердил перевод")
            return
        if response is not None:
            self._post_send_ui(10, response)
            self.transfer_state = next_state
            self.transfer_due = self._now + 20.0

    def _record_bank_marker(self, x, y, z, icon_type):
        scan = self.bank_scan
        if not scan or not scan.get("waiting_marker") or icon_type != 85:
            return
        point = valid_point((x, y, z))
        if point is None or not scan["entries"]:
            return
        scan["waiting_marker"] = False
        number, name = scan["entries"][scan["cursor"]]
        distance = math.dist(scan["origin"][:2], point[:2])
        self.bank_number = number
        if scan["mode"] == "choose":
            self.bank_marker = point
            self.bank_scan = None
            self.bank_phase = "to_bank_entry"
            self.bank_phase_since = self._now
            self._set_nav(point, "bank_marker")
            return
        scan["results"].append((number, name, point, distance))
        scan["cursor"] += 1
        if scan["cursor"] == len(scan["entries"]):
            nearest = min(scan["results"], key=lambda item: item[3])
            if nearest[0] == number:
                self.bank_marker = point
                self.bank_number = number
                self.bank_scan = None
                self.bank_phase = "to_bank_entry"
                self.bank_phase_since = self._now
                self._set_nav(point, "bank_marker")
                return
            scan["mode"] = "choose"
            scan["cursor"] = next(i for i, entry in enumerate(scan["entries"]) if entry[0] == nearest[0])
        scan["deadline"] = self._now + 10.0
        self._quest_menu_pick = ("gps-bank-root", None, scan["deadline"])
        self._send_command("/gps", 2.0)

    def _quest_wait_notice(self, message):
        scan = self.bank_scan
        if not scan or scan.get("retry_at") or not any(word in str(message).casefold() for word in (
                "не флудите", "подождите", "подождать", "слишком часто", "попробуйте позже",
                "повторите попытку позже", "ожидайте")):
            return
        retries = scan.get("wait_retries", 0) + 1
        if retries > 3:
            self.bank_scan = None
            self._quest_menu_pick = None
            self.fail("поиск банка остановлен после трёх ожиданий сервера")
            return
        scan["wait_retries"] = retries
        scan["waiting_marker"] = False
        scan["retry_at"] = self._now + 5.0 + 3.0 * (retries - 1)
        scan["deadline"] = scan["retry_at"] + 10.0
        self._quest_menu_pick = None


__all__ = ["PostQuestController"]
