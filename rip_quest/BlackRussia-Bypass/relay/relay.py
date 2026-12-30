import os
import math
import re
import secrets
import string
import heapq
import select
import socket
import struct
import threading
import time
from collections import deque
from core import logger
from core.http_ping import HttpPrePing
from core.socks import UdpSocket
from core.events import EventBus
from core.api import ScriptApi
from core.loader import load_scripts
from samp_side import parsers as samp_parsers
from samp_side.constants import (
    PacketID as SampID,
    PacketReliability as SampRel,
    RPC as SampRpc,
    PacketPriority as SampPriority,
    FIXED_SAMP_AUTH_KEY,
)
from samp_side.packets import SampDatagramBuilder, SampBodyBuilder, SampRpcBuilder
from br_side import parsers as br_parsers
from br_side.transport import BrReceiveState
from br_side.constants import (
    OutgoingPacketID as BrOutID,
    IncomingPacketID as BrInID,
    PacketReliability as BrRel,
    RPC as BrRpc,
)
from br_side.packets import (
    BrDatagramBuilder,
    BrBodyBuilder,
    BrRpcBuilder,
    InterfaceSyncPayloadBuilder,
    open_connection_request,
)


REL_SAMP_TO_BR = {
    SampRel.UNRELIABLE: BrRel.UNRELIABLE,
    SampRel.UNRELIABLE_SEQUENCED: BrRel.UNRELIABLE_SEQUENCED,
    SampRel.RELIABLE: BrRel.RELIABLE,
    SampRel.RELIABLE_ORDERED: BrRel.RELIABLE_ORDERED,
    SampRel.RELIABLE_SEQUENCED: BrRel.RELIABLE_SEQUENCED,
}

REL_BR_TO_SAMP = {v: k for k, v in REL_SAMP_TO_BR.items()}

PACKET_ID_SAMP_TO_BR = {
    SampID.CONNECTION_REQUEST: BrOutID.CONNECTION_REQUEST,
    SampID.PLAYER_SYNC: 0x1E,
    SampID.VEHICLE_SYNC: 0x22,
    SampID.PASSENGER_SYNC: 33,
    SampID.AIM_SYNC: 0x26,
    SampID.BULLET_SYNC: 0x0C,
    SampID.AUTH_KEY_RESPONSE: BrOutID.AUTH_KEY_RESPONSE,
    SampID.NEW_INCOMING_CONNECTION: BrOutID.NEW_INCOMING_CONNECTION,
    SampID.RECEIVED_STATIC_DATA: BrOutID.RECEIVED_STATIC_DATA,
    SampID.INTERNAL_PING: BrOutID.INTERNAL_PING,
    SampID.CONNECTED_PONG: BrOutID.CONNECTED_PONG,
    SampID.DISCONNECTION_NOTIFICATION: BrOutID.DISCONNECTION_NOTIFICATION,
    SampID.RPC: BrOutID.RPC,
}

PACKET_ID_BR_TO_SAMP = {
    BrInID.AUTH_KEY: SampID.AUTH_KEY,
    0x1E: SampID.PLAYER_SYNC,
    0x22: SampID.VEHICLE_SYNC,
    33: SampID.PASSENGER_SYNC,
    0x26: SampID.AIM_SYNC,
    0x0D: SampID.BULLET_SYNC,
    BrInID.CONNECTION_REQUEST_ACCEPTED: SampID.CONNECTION_REQUEST_ACCEPTED,
    BrInID.INTERNAL_PING: SampID.INTERNAL_PING,
    BrInID.CONNECTED_PONG: SampID.CONNECTED_PONG,
    BrInID.DISCONNECTION_NOTIFICATION: SampID.DISCONNECTION_NOTIFICATION,
    BrInID.RPC: SampID.RPC,
    BrInID.CONNECTION_LOST: SampID.CONNECTION_LOST,
    BrInID.CONNECTION_ATTEMPT_FAILED: SampID.CONNECTION_ATTEMPT_FAILED,
    BrInID.CONNECTION_BANNED: SampID.CONNECTION_BANNED,
    BrInID.INVALID_PASSWORD: SampID.INVALPASSWORD,
}


RPC_ID_SAMP_TO_BR = {
    getattr(SampRpc, name): getattr(BrRpc, name) for name in (
        'CLIENT_JOIN', 'REQUEST_SPAWN', 'SPAWN', 'CHAT',
        'ENTER_VEHICLE', 'EXIT_VEHICLE', 'UPDATE_SCORES_PINGS_IPS',
        'SERVER_COMMAND', 'PICKED_UP_PICKUP', 'DEATH',
    )
}


RPC_ID_SAMP_TO_BR[SampRpc.TOGGLE_SELECT_TEXT_DRAW] = BrRpc.CICK_TEXTDRAW
RPC_ID_BR_TO_SAMP = {
    getattr(BrRpc, name): getattr(SampRpc, name) for name in (
        'SERVER_JOIN', 'SERVER_QUIT', 'INIT_GAME',
        'REQUEST_SPAWN', 'CHAT', 'CLIENT_MESSAGE', 'UPDATE_SCORES_PINGS_IPS',
        'CONNECTION_REJECTED', 'WORLD_PLAYER_ADD', 'WORLD_PLAYER_REMOVE',
        'WORLD_VEHICLE_ADD', 'WORLD_VEHICLE_REMOVE', 'ENTER_VEHICLE',
        'EXIT_VEHICLE', 'SCR_DIALOG_BOX', 'SET_SPAWN_INFO', 'CHAT_BUBBLE',
    )
}

_RPC_BR_TO_SAMP_EXPLICIT = {
    BrRpc.CREATE_PICKUP: SampRpc.CREATE_PICKUP,
    BrRpc.DESTROY_PICKUP: SampRpc.DESTROY_PICKUP,
    BrRpc.SCR_CREATE_3D_TEXT_LABEL: SampRpc.CREATE_3D_TEXT_LABEL,
    BrRpc.SCR_DELETE_3D_TEXT_LABEL: SampRpc.DELETE_3D_TEXT_LABEL,
    BrRpc.SCR_SET_MAP_ICON: SampRpc.SET_MAP_ICON,
    BrRpc.SCR_DISABLE_MAP_ICON: SampRpc.REMOVE_MAP_ICON,
}


_MISSING_EXPLICIT = {
    BrRpc.SCR_SET_PLAYER_POS: SampRpc.SET_PLAYER_POS,
    BrRpc.SCR_SET_PLAYER_POS_FIND_Z: SampRpc.SET_PLAYER_POS_FIND_Z,
    BrRpc.SCR_PUT_PLAYER_IN_VEHICLE: SampRpc.PUT_PLAYER_IN_VEHICLE,
    BrRpc.SCR_SET_PLAYER_HEALTH: SampRpc.SET_PLAYER_HEALTH,
    BrRpc.SCR_SET_PLAYER_ARMOUR: SampRpc.SET_PLAYER_ARMOUR,
    BrRpc.SCR_SET_MAP_ICON: SampRpc.SET_MAP_ICON,
    BrRpc.SCR_DISABLE_MAP_ICON: SampRpc.REMOVE_MAP_ICON,
    BrRpc.SCR_SET_INTERIOR: SampRpc.SET_INTERIOR,
    BrRpc.SCR_VEHICLE_PARAMS: SampRpc.SET_VEHICLE_PARAMS_EX,
    BrRpc.SCR_SET_PLAYER_VELOCITY: SampRpc.SET_PLAYER_VELOCITY,
    BrRpc.SCR_SET_VEHICLE_VELOCITY: SampRpc.SET_VEHICLE_VELOCITY,
    BrRpc.SCR_SET_WEAPON_AMMO: SampRpc.SET_WEAPON_AMMO,
    BrRpc.SET_CHECKPOINT: SampRpc.SET_CHECKPOINT,
    BrRpc.SET_RACE_CHECKPOINT: SampRpc.SET_RACE_CHECKPOINT,
    BrRpc.DISABLE_RACE_CHECKPOINT: SampRpc.DISABLE_RACE_CHECKPOINT,
    BrRpc.SCR_DISPLAY_GAME_TEXT: SampRpc.SHOW_GAME_TEXT,
    BrRpc.SCR_TOGGLE_SELECT_TEXTDRAW: SampRpc.TOGGLE_SELECT_TEXT_DRAW,
    BrRpc.SCR_SET_CAMERA_POS: SampRpc.SET_CAMERA_POS,
    BrRpc.SCR_TOGGLE_PLAYER_CONTROLLABLE: SampRpc.TOGGLE_PLAYER_CONTROLLABLE,
}
RPC_ID_BR_TO_SAMP.update(_MISSING_EXPLICIT)
RPC_ID_BR_TO_SAMP.update(_RPC_BR_TO_SAMP_EXPLICIT)


_ACK_DEFAULT_PING_MS = 100
_ACK_MIN_PING_MS = 30
_ACK_MAX_PING_MS = 500
_ACK_PING_MULTIPLIER = 3.0
_ACK_EWMA_ALPHA = 0.125

MAX_DATAGRAMS_PER_TICK = 64
AUTH_FLOW_PACKET_DELAY = 0.5
SAMP_BATCH_DELAY = 0.005
SAMP_RESEND_INTERVAL = 2.0
BR_RESEND_INTERVAL = 2.0


class BypassRelay:

    def __init__(
        self,
        listen_host: str,
        listen_port: int,
        br_host: str,
        br_port: int,
        *,
        password: str = "",
        auth_auto: bool = True,
        reg_auto: bool = False,
        email: str = "",
        referral: str = "",
        gender: int = 0,
        skin: int = 78,
        relay_toggle_controllable: bool = True,
        damage_ignore: bool = False,
        proxy_host: str = "",
        proxy_port: int = 0,
        proxy_user: str = "",
        proxy_password: str = "",
    ):
        self.listen_host = listen_host
        self.listen_port = int(listen_port)
        self.br_host = br_host
        self.br_port = int(br_port)
        self.proxy_host = proxy_host
        self.proxy_port = int(proxy_port)
        self.proxy_user = proxy_user
        self.proxy_password = proxy_password


        self.password = str(password or "")
        self.auth_auto = bool(auth_auto)
        self.reg_auto = bool(reg_auto)
        self.email = str(email or "")
        self.referral = str(referral or "")
        self.gender = int(gender) if int(gender) in (0, 1) else 0
        self.skin = int(skin) if int(skin) >= 0 else 78

        self.relay_toggle_controllable = bool(relay_toggle_controllable)

        self.damage_ignore = bool(damage_ignore)

        self._br_textdraws: set[int] = set()
        self._br_labels: set[int] = set()

        self._br_dialog_styles: dict[int, int] = {}
        self._last_br_dialog = None
        self._last_queue_position: int | None = None
        self._interior_state = 0

        self._samp_sock: socket.socket | None = None
        self._br_sock: socket.socket | None = None

        self._client_addr: tuple[str, int] | None = None
        self._configured_nickname = os.environ.get("BRBYPASS_NICKNAME") or None
        self._session_nickname: str | None = self._configured_nickname


        self._br_server_auth_key: str | None = None


        self._br_splits: dict = {}
        self._samp_splits: dict = {}


        self._auth_state = {
            "auth_mode": None,
            "pending_step": None,
            "auth_allowed": False,
            "registration_allowed": False,
            "registration_continue_required": False,
            "auth_password_confirmed": False,
            "auth_completed": False,
            "blocked": False,
            "reg_password_confirmed": False,
            "reg_referral_confirmed": False,
            "reg_gender_confirmed": False,
            "reg_skin_confirmed": False,
            "registration_completed": False,
            "_reg_after_password_queued": False,
            "_reg_after_referral_queued": False,
            "_reg_continue_gender_queued": False,
            "_reg_after_gender_queued": False,
            "_registration_finish_queued": False,
            "_auth_password_queued": False,
        }
        self._quest_cinematic_pending = None
        self._quest_dialog_close_at = 0.0
        self._quest_dialog_id = None
        self._quest_menu_pick = None
        self._quest_nav_trace_until = 0.0
        self._quest_bank_state = None
        self._quest_bank_name = None
        self._quest_bank_pin = None
        self._quest_bank_scan = None
        self._quest_bank_accept = None
        self._quest_shop_kind = None
        self._quest_shop_confirmed = False
        self._quest_shop_selection_started = False
        self._quest_shop_ui = 0
        self._quest_shop_open_requested = False
        self._quest_reward_pending = False
        self._quest_helper_marker = None
        self._post_phase = None
        self._post_rewards = {}
        self._post_pending = None
        self._post_cars = []
        self._post_case_count = 0
        self._post_case_opened = 0
        self._post_bonus_pending = False
        self._post_cases_checked = False
        self._post_final_case_checked = False
        self._post_need_loot = False
        self._post_car_quest_done = False
        self._post_parking_car = None
        self._post_balance = None
        self._post_balance_delta = 0
        self._post_cash_since = 0.0
        self._post_cash_ui73_closed = False
        self._post_reward_after_sale = False
        self._post_reward_retry = False
        self._post_command_next_at = 0.0
        self._post_open_wait = None
        self._post_pending_since = 0.0
        self._post_claim_retries = 0
        self._transfer_state = None
        self._transfer_due = 0.0
        self._transfer_source = None
        self._transfer_amount = None
        self._transfer_cash = None

        self._samp_builder = SampDatagramBuilder()
        self._br_builder = BrDatagramBuilder()
        self._br_receive = BrReceiveState()
        self._samp_receive = BrReceiveState({SampRel.RELIABLE, SampRel.RELIABLE_ORDERED,
                                            SampRel.RELIABLE_SEQUENCED})
        self._br_resends = {}
        self._br_last_rx = time.monotonic()
        self._br_silent = False
        self._br_auth_queue = deque()
        self._br_auth_next = 0.0
        self._auth_pending_sent = False
        self._auth_wait_since = None


        self._samp_ack_pending: set[int] = set()
        self._br_ack_pending: set[int] = set()
        self._samp_ping_ms: float = _ACK_DEFAULT_PING_MS
        self._br_ping_ms: float = _ACK_DEFAULT_PING_MS
        self._samp_has_ping: bool = False
        self._br_has_ping: bool = False
        self._samp_next_ack_time: float = time.monotonic()
        self._br_next_ack_time: float = time.monotonic()
        self._samp_pending_out: dict[int, float] = {}
        self._br_pending_out: dict[int, float] = {}
        self._samp_send_queue = []
        self._samp_queue_next = 0.0
        self._samp_queue_bytes = 0
        self._samp_resends = {}
        self._samp_queue_sequence = 0
        self._spawn_info = SampRpcBuilder.spawn_info_payload(skin=self.skin)
        self._init_game_request_queued: bool = False
        self._last_keys_1024: bool = False

        self._br_deferred_queue: deque = deque()
        self._br_deferred_next: float = 0.0


        self.events = EventBus()
        self.api = ScriptApi(self)
        load_scripts(self.api, self.events)


        self._http_pre_ping = HttpPrePing(
            self.br_host,
            enabled=True,
            port=80,
            timeout=5.0,
            http_host="",
            proxy_host=self.proxy_host,
            proxy_port=self.proxy_port,
            proxy_user=self.proxy_user,
            proxy_password=self.proxy_password,
        )

        self._running = False


    def start(self) -> None:
        self._samp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._samp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._samp_sock.bind((self.listen_host, self.listen_port))
        self._samp_sock.setblocking(False)

        if self.proxy_port:
            self._br_sock = UdpSocket(self.proxy_host, self.proxy_port, self.br_host, self.br_port,
                                      self.proxy_user, self.proxy_password)
        else:
            self._br_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if bind_ip := os.environ.get("RAWT_BIND_IP"):
                self._br_sock.bind((bind_ip, 0))
            self._br_sock.setblocking(False)
            self._br_sock.connect((self.br_host, self.br_port))
        self._br_last_rx = time.monotonic()
        self._br_silent = False

        self._running = True

        logger.info(
            f"BRBYPASS listening {self.listen_host}:{self.listen_port} "
            f"-> BlackRussia {self.br_host}:{self.br_port}"
        )


        threading.Thread(
            target=self._http_pre_ping.ping,
            kwargs={"reason": "bypass startup"},
            name="http-pre-ping",
            daemon=True,
        ).start()

        try:
            while self._running:
                now = time.monotonic()
                if self._samp_ack_pending and now >= self._samp_next_ack_time:
                    self._flush_samp_acks()
                if self._br_ack_pending and now >= self._br_next_ack_time:
                    self._flush_br_acks()
                self._service_outgoing()

                readable, _, _ = select.select(
                    [self._samp_sock, self._br_sock],
                    [],
                    [],
                    self._next_poll_timeout(),
                )

                for sock in readable:
                    if sock is self._samp_sock:
                        drained = self._pump_samp()
                        if drained and self._samp_ack_pending:
                            self._flush_samp_acks(force=True)
                    elif sock is self._br_sock:
                        drained = self._pump_br()
                        if drained and self._br_ack_pending:
                            self._flush_br_acks(force=True)

                self._service_outgoing()
                now = time.monotonic()
                if self._samp_ack_pending and now >= self._samp_next_ack_time:
                    self._flush_samp_acks()
                if self._br_ack_pending and now >= self._br_next_ack_time:
                    self._flush_br_acks()

        finally:
            try:
                if self._samp_ack_pending:
                    self._flush_samp_acks(force=True)
                if self._br_ack_pending:
                    self._flush_br_acks(force=True)
            except Exception:
                pass
            self.stop()

    def _service_outgoing(self) -> None:
        self._process_br_resends()
        if (not getattr(self, '_br_silent', False) and getattr(self, '_auth_state', {}).get('auth_completed')
                and self._br_resends and time.monotonic() - self._br_last_rx > 6
                and time.monotonic() - min(item['sent'] for item in self._br_resends.values()) > 6):
            self._br_silent = True
            logger.warn('[NET] BR silent: no server packets or transport ACK for 6 s; pause route')
        self._process_br_deferred()
        self._process_br_auth()
        self._post_watchdog(time.monotonic())
        if (self._transfer_state not in (None, "done", "error") and self._transfer_due
                and time.monotonic() > self._transfer_due):
            logger.warn(f"[TRANSFER] error: нет ответа банка на шаге {self._transfer_state}")
            self._transfer_state = "error"
        if getattr(self, "_post_phase", None) in ("cash_wait", "final_cash_wait") and time.monotonic() - self._post_cash_since > 10:
            logger.warn("[POST] UI127 не пришёл за 10 с; продолжаем без точного баланса")
            if self._post_phase == "final_cash_wait":
                self._post_finish_chain()
            else:
                self._post_after_cash(False)
        scan = getattr(self, "_quest_bank_scan", None)
        if scan and scan.get("retry_at") and time.monotonic() >= scan["retry_at"]:
            scan["retry_at"] = 0.0
            scan["deadline"] = time.monotonic() + 10.0
            self._quest_menu_pick = ("gps-bank-root", None, scan["deadline"])
            body = BrRpcBuilder.rpc_body(BrRpcBuilder.create(
                BrRpc.SERVER_COMMAND, BrRpcBuilder.server_command_payload("/gps")))
            self._schedule_br_deferred([{"body": body, "reliability": BrRel.RELIABLE,
                                         "ordering_channel": 0}], delay=0.05)
            logger.info(f"[QUEST] повторяем GPS для банка {scan['cursor'] + 1}/{len(scan['entries'])} после паузы")
        if scan and time.monotonic() > scan["deadline"]:
            logger.info("[QUEST] поиск банка остановлен: истекло ожидание меню или метки")
            self._quest_bank_scan = None
            self._quest_menu_pick = None
        if self._quest_dialog_close_at and time.monotonic() >= self._quest_dialog_close_at:
            self._quest_dialog_close_at = 0.0
            body = BrBodyBuilder.create(BrOutID.USER_INTERFACE_SYNC,
                                        InterfaceSyncPayloadBuilder.create(10, {"r": 0, "i": "", "l": -1}))
            self._send_entries_to_br([{"body": body, "reliability": BrRel.RELIABLE,
                                       "ordering_channel": 0}])
            logger.info(f"[QUEST] dialog auto-closed id={self._quest_dialog_id}")
        if self._auth_pending_sent and self._auth_wait_since is not None:
            if time.monotonic() - self._auth_wait_since >= 15:
                logger.warn(f'[AUTH] Waiting 15s for application response: step={self._auth_state["pending_step"]}, '
                            f'unacknowledged_transport_packets={len(self._br_resends)}')
                self._auth_wait_since = time.monotonic()
        self._process_samp_queue(force=False)
        self._process_samp_resends()
        self._flush_samp_acks()
        self._flush_br_acks()

    def _next_poll_timeout(self) -> float:
        now = time.monotonic()
        deadlines = [now + 0.02]
        if self._samp_send_queue:
            deadlines.append(self._samp_queue_next)
        if self._samp_resends:
            deadlines.append(min(item['next'] for item in self._samp_resends.values()))
        if self._br_deferred_queue:
            deadlines.append(self._br_deferred_next)
        if self._br_auth_queue:
            deadlines.append(self._br_auth_next)
        if self._br_resends:
            deadlines.append(min(item['next'] for item in self._br_resends.values()))
        if self._samp_ack_pending:
            deadlines.append(self._samp_next_ack_time)
        if self._br_ack_pending:
            deadlines.append(self._br_next_ack_time)
        return max(0.0, min(deadlines) - now)

    def stop(self) -> None:
        self._running = False

        for sock_attr in ("_samp_sock", "_br_sock"):
            sock = getattr(self, sock_attr)

            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

            setattr(self, sock_attr, None)

    def _pump_samp(self) -> bool:
        assert self._samp_sock is not None

        pump_started = time.perf_counter()
        for _ in range(MAX_DATAGRAMS_PER_TICK):
            if time.perf_counter() - pump_started >= 0.003:
                return False
            try:
                data, addr = self._samp_sock.recvfrom(4096)
            except BlockingIOError:
                return True
            except ConnectionResetError:


                if self._client_addr is not None:
                    logger.warn(
                        f"SAMP client {self._client_addr[0]}:{self._client_addr[1]} "
                        f"disconnected (connection reset), waiting for new client"
                    )
                    self._client_addr = None
                continue

            if not data:
                continue

            if addr != self._client_addr:
                logger.info(f"SAMP client connected: {addr[0]}:{addr[1]}")
                self._client_addr = addr
                self._session_nickname = self._configured_nickname
                self._reset_counters()

            try:
                self._handle_samp_datagram(data)
                self._service_outgoing()
            except Exception as exc:
                logger.error(f"samp datagram handling failed: {exc}")
        return False

    def _pump_br(self) -> bool:
        assert self._br_sock is not None

        pump_started = time.perf_counter()
        for _ in range(MAX_DATAGRAMS_PER_TICK):
            if time.perf_counter() - pump_started >= 0.003:
                return False
            try:
                data = self._br_sock.recv(4096)
            except BlockingIOError:
                return True
            except ConnectionResetError:
                continue

            if not data:
                continue

            try:
                self._handle_br_datagram(data)
                self._service_outgoing()
            except Exception as exc:
                logger.error(f"br datagram handling failed: {exc}")
        return False

    def _emit(self, name, *args) -> bool:

        bus = getattr(self, 'events', None)
        if bus is None:
            return False
        try:
            return bool(bus.emit(name, *args))
        except Exception as exc:
            logger.warn(f'script event {name} failed: {exc}')
            return False

    def _send_to_samp(self, datagram: bytes) -> None:
        if self._samp_sock is None or self._client_addr is None:
            return

        self._samp_sock.sendto(datagram, self._client_addr)

    def _send_to_br(self, datagram: bytes) -> None:
        if self._br_sock is None:
            return

        self._br_sock.send(datagram)

    def _reset_counters(self) -> None:
        self._br_last_rx = time.monotonic()
        self._br_silent = False
        self._samp_builder.message_number = 0
        self._br_builder.message_number = 0
        self._br_builder.ordering_indices = [0] * 16
        self._br_receive = BrReceiveState()
        self._samp_receive = BrReceiveState({SampRel.RELIABLE, SampRel.RELIABLE_ORDERED,
                                            SampRel.RELIABLE_SEQUENCED})
        self._br_resends.clear()
        self._br_auth_queue.clear()
        self._br_auth_next = 0.0
        self._auth_pending_sent = False
        self._auth_wait_since = None
        self._samp_builder.split_packet_id = 0
        self._br_builder.split_packet_id = 0
        self._br_server_auth_key = None
        self._br_splits.clear()
        self._samp_splits.clear()
        self._samp_ack_pending.clear()
        self._br_ack_pending.clear()
        self._samp_pending_out.clear()
        self._br_pending_out.clear()
        self._samp_ping_ms = _ACK_DEFAULT_PING_MS
        self._br_ping_ms = _ACK_DEFAULT_PING_MS
        self._samp_has_ping = False
        self._br_has_ping = False
        now = time.monotonic()
        self._samp_next_ack_time = now
        self._br_next_ack_time = now
        self._samp_send_queue.clear()
        self._samp_queue_next = 0.0
        self._samp_queue_bytes = 0
        self._samp_resends.clear()
        self._samp_builder.ordering_indices = [0] * 32
        self._samp_queue_sequence = 0
        self._spawn_info = SampRpcBuilder.spawn_info_payload(skin=self.skin)
        self._init_game_request_queued = False
        self._last_keys_1024 = False
        self._last_queue_position = None
        self._interior_state = 0
        self._br_deferred_queue.clear()
        self._br_deferred_next = 0.0
        self._auth_reset_state()


    @staticmethod
    def _compressed_uint16_bits(value: int) -> int:
        value &= 0xFFFF
        if value >= 0x100:
            return 17
        if value >= 0x10:
            return 10
        return 6

    @staticmethod
    def _build_ranges(ids: list[int]) -> list[tuple[int, int]]:
        if not ids:
            return []
        ranges: list[tuple[int, int]] = []
        start = end = ids[0]
        for n in ids[1:]:
            if n == end + 1:
                end = n
            else:
                ranges.append((start, end))
                start = end = n
        ranges.append((start, end))
        return ranges

    @classmethod
    def _take_ranges_for_ack_datagram(
        cls,
        ranges: list[tuple[int, int]],
        max_bytes: int = 500,
    ) -> list[tuple[int, int]]:
        selected: list[tuple[int, int]] = []
        range_bits = 0
        for rmin, rmax in ranges:
            candidate_count = len(selected) + 1
            candidate_range_bits = range_bits + (17 if rmin == rmax else 33)
            total_bits = (
                1
                + cls._compressed_uint16_bits(candidate_count)
                + candidate_range_bits
            )
            if selected and (total_bits + 7) // 8 > max_bytes:
                break
            selected.append((rmin, rmax))
            range_bits = candidate_range_bits
        return selected

    def _ack_delay(self, ping_ms: float) -> float:
        return max(_ACK_MIN_PING_MS, ping_ms) * (_ACK_PING_MULTIPLIER / 4.0) / 1000.0

    def _update_ping_from_rtt(self, side: str, sample_ms: float) -> None:
        if sample_ms <= 0:
            return
        sample_ms = max(_ACK_MIN_PING_MS, min(_ACK_MAX_PING_MS, sample_ms))
        if side == "samp":
            if not self._samp_has_ping:
                self._samp_ping_ms = sample_ms
                self._samp_has_ping = True
            else:
                self._samp_ping_ms += (sample_ms - self._samp_ping_ms) * _ACK_EWMA_ALPHA
        else:
            if not self._br_has_ping:
                self._br_ping_ms = sample_ms
                self._br_has_ping = True
            else:
                self._br_ping_ms += (sample_ms - self._br_ping_ms) * _ACK_EWMA_ALPHA

    def _queue_samp_ack(self, msg_num: int) -> None:
        self._samp_ack_pending.add(int(msg_num) & 0xFFFF)

    def _queue_br_ack(self, msg_num: int) -> None:
        self._br_ack_pending.add(int(msg_num) & 0xFFFF)

    def _flush_samp_acks(self, force: bool = False) -> None:
        if not self._samp_ack_pending:
            return
        now = time.monotonic()
        if not force and now < self._samp_next_ack_time:
            return
        ids = sorted(self._samp_ack_pending)
        ranges = self._build_ranges(ids)
        selected_ranges = self._take_ranges_for_ack_datagram(ranges, max_bytes=500)
        if not selected_ranges:
            return
        last_selected_id = selected_ranges[-1][1]
        selected_ids = [n for n in ids if n <= last_selected_id]
        covered = sum(r[1] - r[0] + 1 for r in selected_ranges)
        if len(selected_ids) != covered:
            selected_ids = ids[:covered]
        self._samp_ack_pending.difference_update(selected_ids)
        try:
            datagram = self._samp_builder.build_ack(selected_ids)
        except ValueError as exc:
            logger.warn(f"samp ack build failed: {exc}")
            return
        self._send_to_samp(datagram)
        now = time.monotonic()
        delay = self._ack_delay(self._samp_ping_ms)
        if self._samp_ack_pending:
            self._samp_next_ack_time = now
        else:
            self._samp_next_ack_time = now + delay

    def _flush_br_acks(self, force: bool = False) -> None:
        if not self._br_ack_pending:
            return
        now = time.monotonic()
        if not force and now < self._br_next_ack_time:
            return
        ids = sorted(self._br_ack_pending)
        ranges = self._build_ranges(ids)
        selected_ranges = self._take_ranges_for_ack_datagram(ranges, max_bytes=500)
        if not selected_ranges:
            return
        last_selected_id = selected_ranges[-1][1]
        selected_ids = [n for n in ids if n <= last_selected_id]
        covered = sum(r[1] - r[0] + 1 for r in selected_ranges)
        if len(selected_ids) != covered:
            selected_ids = ids[:covered]
        self._br_ack_pending.difference_update(selected_ids)
        try:
            datagram = self._br_builder.build_ack(selected_ids)
        except ValueError as exc:
            logger.warn(f"br ack build failed: {exc}")
            return
        self._send_to_br(datagram)
        now = time.monotonic()
        delay = self._ack_delay(self._br_ping_ms)
        if self._br_ack_pending:
            self._br_next_ack_time = now
        else:
            self._br_next_ack_time = now + delay


    def _schedule_br_deferred(self, entries: list[dict], delay: float = 0.05) -> None:
        now = time.monotonic()
        was_empty = not self._br_deferred_queue
        self._br_deferred_queue.append((entries, delay))
        if was_empty:
            self._br_deferred_next = now + delay
        logger.info(f"[DEFERRED] Scheduled {len(entries)} entries, queue={len(self._br_deferred_queue)} delay={delay}")

    def _process_br_deferred(self) -> None:
        if not self._br_deferred_queue:
            return
        now = time.monotonic()
        if now < self._br_deferred_next:
            return
        entries, _ = self._br_deferred_queue[0]
        late_ms = max(0.0, (now - self._br_deferred_next) * 1000)
        try:
            if not self._send_entries_to_br(entries):
                self._br_deferred_next = now + 0.02
                return
            self._br_deferred_queue.popleft()
            logger.debug(f'[DEFERRED] Sent {len(entries)} entries; scheduler_late_ms={late_ms:.1f}')
        except Exception as exc:

            self._br_deferred_queue.popleft()
            logger.warn(f"deferred send failed: {exc}")
        if self._br_deferred_queue:
            _, next_delay = self._br_deferred_queue[0]
            self._br_deferred_next = now + next_delay
        else:
            self._br_deferred_next = 0.0


    def _auth_reset_state(self) -> None:
        self._quest_cinematic_pending = None
        self._quest_dialog_close_at = 0.0
        self._quest_dialog_id = None
        self._quest_menu_pick = None
        self._quest_nav_trace_until = 0.0
        self._quest_bank_state = None
        self._quest_bank_name = None
        self._quest_bank_pin = None
        self._quest_bank_scan = None
        self._quest_bank_accept = None
        self._quest_shop_kind = None
        self._quest_shop_confirmed = False
        self._quest_shop_selection_started = False
        self._quest_shop_ui = 0
        self._quest_shop_open_requested = False
        self._quest_reward_pending = False
        self._quest_helper_marker = None
        self._post_phase = None
        self._post_rewards = {}
        self._post_pending = None
        self._post_cars = []
        self._post_case_count = 0
        self._post_case_opened = 0
        self._post_bonus_pending = False
        self._post_cases_checked = False
        self._post_final_case_checked = False
        self._post_need_loot = False
        self._post_car_quest_done = False
        self._post_parking_car = None
        self._post_balance = None
        self._post_balance_delta = 0
        self._post_cash_since = 0.0
        self._post_cash_ui73_closed = False
        self._post_reward_after_sale = False
        self._post_reward_retry = False
        self._post_command_next_at = 0.0
        self._post_open_wait = None
        self._post_pending_since = 0.0
        self._post_claim_retries = 0
        self._transfer_state = None
        self._transfer_due = 0.0
        self._transfer_source = None
        self._transfer_amount = None
        self._transfer_cash = None
        s = self._auth_state
        s.update({
            "auth_mode": None,
            "pending_step": None,
            "auth_allowed": False,
            "registration_allowed": False,
            "registration_continue_required": False,
            "auth_password_confirmed": False,
            "auth_completed": False,
            "blocked": False,
            "reg_password_confirmed": False,
            "reg_referral_confirmed": False,
            "reg_gender_confirmed": False,
            "reg_skin_confirmed": False,
            "registration_completed": False,
            "_reg_after_password_queued": False,
            "_reg_after_referral_queued": False,
            "_reg_continue_gender_queued": False,
            "_reg_after_gender_queued": False,
            "_registration_finish_queued": False,
            "_auth_password_queued": False,
        })

    def _auth_set_pending(self, step: str) -> None:
        self._auth_state["pending_step"] = step
        self._auth_pending_sent = False
        logger.info(f"[AUTH] Pending step: {step}")

    def _check_blocked_dialog(self, title: str) -> None:
        plain = re.sub(r"\{[0-9a-fA-F]{6}\}", "", title).casefold()
        if "аккаунт заблокирован" in plain and not self._auth_state.get("blocked"):
            self._auth_state["blocked"] = True
            logger.info("[ACCOUNT] blocked")

    def _auth_confirm_pending(self) -> str | None:
        s = self._auth_state
        step = s.get("pending_step")
        if step is None or not self._auth_pending_sent:
            logger.info('[AUTH] Ignoring confirmation: no password/registration step sent yet')
            return None
        self._auth_pending_sent = False
        self._auth_wait_since = None

        s["pending_step"] = None

        if step == "auth_password":
            s["auth_password_confirmed"] = True
            s["auth_completed"] = True
            logger.info("[AUTH] Auth password confirmed вЂ” completed")
        elif step == "reg_password":
            s["reg_password_confirmed"] = True
            logger.info("[AUTH] Registration password confirmed")
        elif step == "reg_referral":
            s["reg_referral_confirmed"] = True
            logger.info("[AUTH] Referral confirmed")
        elif step == "reg_gender":
            s["reg_gender_confirmed"] = True
            logger.info("[AUTH] Gender confirmed")
        elif step == "reg_skin":
            s["reg_skin_confirmed"] = True
            logger.info("[AUTH] Skin confirmed вЂ” need finish {\"c\":1}")
        return step

    def _send_br_interface(self, packet_name: str, builder_fn, *args, **kwargs) -> None:
        try:
            inner = builder_fn(*args, **kwargs)
            body = BrBodyBuilder.create(BrOutID.USER_INTERFACE_SYNC, inner)
        except (ValueError, TypeError) as exc:
            logger.warn(f'[AUTH] {packet_name} build failed: {exc}')
            raise
        step = {
            'interface_auth_password': 'auth_password',
            'interface_register_password': 'reg_password',
            'interface_register_referral': 'reg_referral',
            'interface_register_gender': 'reg_gender',
        }.get(packet_name)
        was_empty = not self._br_auth_queue
        self._br_auth_queue.append((packet_name, step, {
            'body': body, 'reliability': BrRel.RELIABLE_ORDERED, 'ordering_channel': 0,
        }))
        if was_empty:
            self._br_auth_next = time.monotonic() + AUTH_FLOW_PACKET_DELAY
        logger.info(f'[AUTH] Queued {packet_name}; spacing={AUTH_FLOW_PACKET_DELAY}s')

    def _process_br_auth(self) -> None:
        if not self._br_auth_queue or time.monotonic() < self._br_auth_next:
            return
        name, step, entry = self._br_auth_queue[0]
        if not self._send_entries_to_br([entry]):
            self._br_auth_next = time.monotonic() + AUTH_FLOW_PACKET_DELAY
            return
        self._br_auth_queue.popleft()
        if step is not None and self._auth_state['pending_step'] == step:
            self._auth_pending_sent = True
            self._auth_wait_since = time.monotonic()
        if name == 'interface_register_skin':
            self._auth_state['reg_skin_confirmed'] = True
        elif name == 'interface_register_finish':
            self._auth_state.update(registration_completed=True, auth_completed=True,
                                    auth_allowed=False, registration_allowed=False,
                                    registration_continue_required=False)
        logger.info(f'[AUTH] Submitted {name} to reliable transport')
        self._br_auth_next = (time.monotonic() + AUTH_FLOW_PACKET_DELAY
                              if self._br_auth_queue else 0.0)

    def _queue_quest_cinematic_skip(self, name: str) -> None:
        self._schedule_br_deferred([{
            'body': BrBodyBuilder.create(
                BrOutID.USER_INTERFACE_SYNC,
                InterfaceSyncPayloadBuilder.create(76, {'t': 1})),
            'reliability': BrRel.RELIABLE,
            'ordering_channel': 0,
        }])
        logger.info(f"[QUEST] cinematic skip queued: {name}")

    def _queue_samp_entry(self, entry: dict, priority: int) -> None:
        if not self._samp_send_queue:
            self._samp_queue_next = time.monotonic() + SAMP_BATCH_DELAY
        self._samp_queue_sequence += 1
        self._samp_queue_bytes += len(entry['body']) + 12
        heapq.heappush(self._samp_send_queue,
                       (priority, self._samp_queue_sequence, entry))

    def _process_samp_queue(self, force: bool = True) -> None:
        if not self._samp_send_queue:
            return
        if not force and self._samp_queue_bytes < 500 and time.monotonic() < self._samp_queue_next:
            return
        entries = []
        for _ in range(min(256, len(self._samp_send_queue))):
            _, _, entry = heapq.heappop(self._samp_send_queue)
            self._samp_queue_bytes -= len(entry['body']) + 12
            entries.append(entry)
        self._send_entries_to_samp(entries)
        if not self._samp_send_queue:
            self._samp_queue_bytes = 0
        self._samp_queue_next = time.monotonic() if self._samp_send_queue else 0.0

    def _queue_samp_class_response(self) -> None:

        self._queue_samp_entry({
            'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(
                SampRpc.REQUEST_CLASS, b'\x01' + self._spawn_info)),
            'reliability': SampRel.RELIABLE,
            'ordering_channel': 0,
            'local_class_response': True,
        }, SampPriority.MEDIUM_PRIORITY)

    def _queue_init_game_response(self) -> None:

        if self._init_game_request_queued:
            return
        payload, bitlen = BrRpcBuilder.request_class_payload(0)
        self._schedule_br_deferred([{
            'body': BrRpcBuilder.rpc_body(BrRpcBuilder.create(
                BrRpc.REQUEST_CLASS, payload, bitlen)),
            'reliability': BrRel.RELIABLE,
            'ordering_channel': 0,
        }, {
            'body': BrBodyBuilder.create(BrOutID.USER_INTERFACE_SYNC,
                                         InterfaceSyncPayloadBuilder.appmetrica()),
            'reliability': BrRel.RELIABLE,
            'ordering_channel': 0,
        }], delay=0.0)
        self._init_game_request_queued = True
        logger.info('[AUTH] INIT_GAME received -> queued BR RequestClass(0) + AppMetrica')

    def _auth_handle_interface_sync(self, parsed: dict) -> None:
        state = parsed.get("state")
        s = self._auth_state

        if state == "auth_allowed":
            if s["auth_mode"] == "auth" and s["_auth_password_queued"]:
                return
            s.update({
                "auth_mode": "auth",
                "auth_allowed": True,
                "registration_allowed": False,
                "registration_continue_required": False,
                "pending_step": None,
            })
            logger.info("[AUTH] Server: auth_allowed")
            if self.auth_auto and self.password and not s["_auth_password_queued"]:
                s["_auth_password_queued"] = True
                self._auth_set_pending("auth_password")
                self._send_br_interface(
                    "interface_auth_password",
                    InterfaceSyncPayloadBuilder.auth_password,
                    self.password,
                )
            elif not self.auth_auto or not self.password:
                logger.warn('[AUTH] Login not started: auth_auto disabled or password empty')
            return

        if state == "registration_allowed":
            if s["auth_mode"] == "registration" and (
                s["pending_step"] is not None or s["reg_password_confirmed"]
            ):
                return
            s.update({
                "auth_mode": "registration",
                "registration_allowed": True,
                "auth_allowed": False,
                "registration_continue_required": False,
                "pending_step": None,
            })
            logger.info("[AUTH] Server: registration_allowed")
            if self.reg_auto and self.password and not s["reg_password_confirmed"]:
                self._auth_set_pending("reg_password")
                self._send_br_interface(
                    "interface_register_password",
                    InterfaceSyncPayloadBuilder.register_password,
                    self.password,
                    self.email,
                )
            elif not self.reg_auto or not self.password:
                logger.warn('[AUTH] Registration not started: reg_auto disabled or password empty')
            return

        if state == "ack_auth":
            confirmed = self._auth_confirm_pending()
            logger.info(f"[AUTH] Server ACK t:0 confirmed={confirmed}")
            if confirmed == "auth_password" and self._quest_cinematic_pending:
                self._queue_quest_cinematic_skip(self._quest_cinematic_pending)
                self._quest_cinematic_pending = None
            self._auth_maybe_next_registration_step()
            return

        if state == "registration_continue_required":
            if s['registration_continue_required']:
                return
            if s['pending_step'] == 'auth_password' and not self._auth_pending_sent:
                logger.warn('[AUTH] Ignoring t:3 before queued password was sent')
                return
            self._auth_pending_sent = False
            s.update({
                "auth_mode": "registration_continue",
                "auth_allowed": False,
                "registration_allowed": False,
                "registration_continue_required": True,
            })
            if s["pending_step"] == "auth_password":
                s["auth_password_confirmed"] = True
            s["pending_step"] = None
            logger.info("[AUTH] Server: registration_continue_required (t:3)")
            self._auth_maybe_next_registration_step()
            return

    def _auth_maybe_next_registration_step(self) -> None:
        s = self._auth_state
        if not self.reg_auto:
            return
        if s["registration_completed"]:
            return
        if s["pending_step"] is not None:
            return


        if s["registration_allowed"] and s["reg_password_confirmed"] and not s["reg_referral_confirmed"]:
            if s["_reg_after_password_queued"]:
                return
            s["_reg_after_password_queued"] = True
            self._send_br_interface(
                "interface_register_unknown_after_password",
                InterfaceSyncPayloadBuilder.register_unknown_after_password,
            )

            self._auth_set_pending("reg_referral")
            self._send_br_interface(
                "interface_register_referral",
                InterfaceSyncPayloadBuilder.register_referral,
                self.referral,
            )
            return


        if s["registration_allowed"] and s["reg_referral_confirmed"] and not s["reg_gender_confirmed"]:
            if s["_reg_after_referral_queued"]:
                return
            s["_reg_after_referral_queued"] = True
            self._auth_set_pending("reg_gender")
            self._send_br_interface(
                "interface_register_gender",
                InterfaceSyncPayloadBuilder.register_gender,
                self.gender,
            )
            return


        if s["registration_continue_required"] and not s["reg_gender_confirmed"]:
            if s["_reg_continue_gender_queued"]:
                return
            s["_reg_continue_gender_queued"] = True
            self._auth_set_pending("reg_gender")
            self._send_br_interface(
                "interface_register_gender",
                InterfaceSyncPayloadBuilder.register_gender,
                self.gender,
            )
            return


        if (s["registration_allowed"] or s["registration_continue_required"]) and s["reg_gender_confirmed"] and not s["reg_skin_confirmed"]:
            if s["_reg_after_gender_queued"]:
                return
            s["_reg_after_gender_queued"] = True

            self._send_br_interface(
                "interface_register_skin",
                lambda: InterfaceSyncPayloadBuilder.register_skin(self.skin),
            )

            if not s["_registration_finish_queued"]:
                s["_registration_finish_queued"] = True
                self._send_br_interface(
                    "interface_register_finish",
                    InterfaceSyncPayloadBuilder.register_finish,
                )
                logger.info("[AUTH] Registration skin and finish queued")
            return


        if (s["registration_allowed"] or s["registration_continue_required"]) and s["reg_skin_confirmed"] and not s["registration_completed"] and not s["_registration_finish_queued"]:
            s["_registration_finish_queued"] = True
            self._send_br_interface(
                "interface_register_finish",
                InterfaceSyncPayloadBuilder.register_finish,
            )
            logger.info("[AUTH] Registration finish queued")
            return


    def _handle_samp_datagram(self, data: bytes) -> None:


        if data[:4] == b'SAMP':
            logger.packet("SMP>BR", f"SAMP-magic passthrough ({len(data)}B raw)")
            self._send_to_br(data)
            return


        events = samp_parsers.parse_datagram(
            data,
            decrypt_port=self.listen_port,
            split_store=self._samp_splits,
            receive_state=self._samp_receive,
        )

        for event in events:
            if event.get("kind") in ("packet", "fragment", "duplicate") and event.get("reliability") in (
                SampRel.RELIABLE,
                SampRel.RELIABLE_ORDERED,
                SampRel.RELIABLE_SEQUENCED,
            ):
                self._queue_samp_ack(event["message_number"])

        for event in events:
            kind = event.get("kind")

            if kind == 'ack':
                self._handle_samp_ack(event['ranges'])
            elif kind == "offline":
                self._samp_offline_to_br(event)

            elif kind == "fragment":
                pass

            elif kind == "packet":
                if self._emit("OnPacketSAMPReceive", event):
                    continue
                translated = self._translate_samp_packet(event)

                if translated and not self._emit("OnSendPacketBR", translated):
                    self._send_entries_to_br(translated)

            elif kind == "raw":
                logger.debug(
                    f"SMP>BR raw {len(data)}B dropped: {data[:16].hex()}"
                )

    def _samp_offline_to_br(self, event: dict) -> None:
        packet_id = event["packet_id"]

        if packet_id == SampID.OPEN_CONNECTION_REQUEST:
            parsed = samp_parsers.parse_open_connection_request(
                event["body"]
            )
            cookie = parsed["cookie"] if parsed else None

            logger.info(
                "OPEN_CONNECTION_REQUEST "
                + (f"cookie={cookie}" if cookie is not None else "(short)")
                + " -> sending BR OPEN_CONNECTION_REQUEST"
            )

            self._reset_counters()
            self._send_to_br(open_connection_request())
            return

        logger.debug(
            f"samp offline id={packet_id} ignored "
            f"(only OPEN_CONNECTION_REQUEST expected from client)"
        )

    def _translate_samp_packet(self, event: dict) -> list[dict]:

        body = event["body"]

        if not body:
            return []

        packet_id = body[0]
        payload = body[1:]
        name = samp_parsers.PACKET_BODY_NAMES.get(packet_id, f"id_{packet_id}")

        br_reliability = REL_SAMP_TO_BR.get(
            event["reliability"],
            BrRel.RELIABLE,
        )
        br_channel = (event.get("ordering_channel") or 0) & 0x0F


        if packet_id == SampID.OPEN_CONNECTION_REQUEST:
            return []

        if packet_id == SampID.CONNECTION_REQUEST:
            logger.info("CONNECTION_REQUEST -> BR CONNECTION_REQUEST")
            return [{
                "body": BrBodyBuilder.connection_request(),
                "reliability": BrRel.RELIABLE,
                "ordering_channel": 0,
            }]

        if packet_id == SampID.AUTH_KEY_RESPONSE:
            parsed = samp_parsers.parse_auth_key_response(payload)

            if parsed is None:
                logger.warn("bad samp AUTH_KEY_RESPONSE body")
                return []

            br_key = self._br_server_auth_key

            if not br_key:
                logger.warn(
                    "AUTH_KEY_RESPONSE from client before BR AUTH_KEY вЂ” "
                    "dropped"
                )
                return []

            logger.info(
                f"AUTH_KEY_RESPONSE <- client "
                f"(key={parsed['key'][:12]}..., ignored) -> "
                f"BR response derived from server key {br_key[:12]}..."
            )

            try:


                br_body = BrBodyBuilder.auth_key_response(br_key)
            except ValueError as exc:
                logger.error(f"auth key derivation failed: {exc}")
                return []

            return [{
                "body": br_body,
                "reliability": BrRel.RELIABLE,
                "ordering_channel": 0,
            }]

        if packet_id == SampID.NEW_INCOMING_CONNECTION:
            logger.info(
                "NEW_INCOMING_CONNECTION -> BR "
                f"(rewritten to {self.br_host}:{self.br_port})"
            )

            return [{
                "body": BrBodyBuilder.new_incoming_connection(
                    self.br_host,
                    self.br_port,
                ),
                "reliability": BrRel.RELIABLE,
                "ordering_channel": 0,
            }]

        if packet_id == SampID.RPC:
            return self._translate_samp_rpc(
                payload,
                br_reliability,
                br_channel,
            )

        if packet_id == SampID.DETECT_LOST_CONNECTIONS:
            logger.debug("DETECT_LOST_CONNECTIONS dropped (no BR analog)")
            return []

        if packet_id == SampID.RECEIVED_STATIC_DATA:

            return [{
                "body": bytes([BrOutID.RECEIVED_STATIC_DATA]),
                "reliability": BrRel.UNRELIABLE,
                "encrypt": True,
                "ordering_channel": 0,
            }]


        if packet_id in (SampID.PLAYER_SYNC, SampID.VEHICLE_SYNC, SampID.PASSENGER_SYNC, SampID.AIM_SYNC, SampID.BULLET_SYNC):
            try:
                from core.bitstream import BitStream as _BSS
                br_payload = payload
                if packet_id == SampID.PLAYER_SYNC:
                    _bs = _BSS(payload)
                    _lr = _bs.read_int16(); _ud = _bs.read_int16(); _keys = _bs.read_uint16()
                    _x = _bs.read_float(); _y = _bs.read_float(); _z = _bs.read_float()
                    _qw = _bs.read_float(); _qx = _bs.read_float(); _qy = _bs.read_float(); _qz = _bs.read_float()
                    _raw_facing = _qz if _qw == _qx == _qy == 0.0 else None
                    if _qw == _qx == _qy == 0.0:
                        if not math.isfinite(_qz):
                            raise ValueError('invalid RakSAMP facing angle')
                        # RakSAMP writes the facing angle in degrees into quaternion[3].
                        _angle = math.radians(_qz) * 0.5
                        _qw, _qz = math.cos(_angle), math.sin(_angle)
                    _now = time.monotonic()
                    _previous = getattr(self, '_last_onfoot_sync', None)
                    self._last_onfoot_sync = (_now, _x, _y, _z)
                    _h = _bs.read_uint8(); _a = _bs.read_uint8()
                    _add = _bs.read_bits(2); _wp = _bs.read_bits(6)
                    _spec = _bs.read_uint8()
                    _vx = _bs.read_float(); _vy = _bs.read_float(); _vz = _bs.read_float()
                    if _previous and _vx == _vy == _vz == 0.0:
                        _dt = _now - _previous[0]
                        _dx, _dy, _dz = _x - _previous[1], _y - _previous[2], _z - _previous[3]
                        _step = math.hypot(_dx, _dy)
                        if 0.01 < _dt < 0.5 and 0.03 < _step < 4.3 and abs(_dz) < 0.3:
                            _speed = min(_step / _dt, 12.0)
                            _vx, _vy = _dx / _step * _speed * 0.02, _dy / _step * _speed * 0.02
                            if _lr == _ud == _keys == 0:
                                _ud = -80
                    _sx = _bs.read_float(); _sy = _bs.read_float(); _sz = _bs.read_float()
                    _surf = _bs.read_uint16()
                    _anim = _bs.read_int32() if _bs.remaining_bits >= 32 else 0
                    _anim2 = _bs.read_int16() if _bs.remaining_bits >= 16 else 0xFF  # BR phone sync trailer.
                    _bs2 = _BSS()
                    _bs2.write_int16(_lr); _bs2.write_int16(_ud); _bs2.write_uint16(_keys)
                    _bs2.write_float(_x); _bs2.write_float(_y); _bs2.write_float(_z)
                    _bs2.write_float(_qw); _bs2.write_float(_qx); _bs2.write_float(_qy); _bs2.write_float(_qz)
                    _bs2.write_uint16(_h); _bs2.write_uint16(_a)
                    _bs2.write_uint8(_wp & 0x3F); _bs2.write_uint8(_spec)
                    _bs2.write_float(_vx); _bs2.write_float(_vy); _bs2.write_float(_vz)
                    _bs2.write_float(_sx); _bs2.write_float(_sy); _bs2.write_float(_sz)
                    _bs2.write_uint16(_surf)
                    _bs2.write_int32(_anim)
                    _bs2.write_int16(_anim2)
                    br_payload = _bs2.get_bytes()
                    _marker = getattr(self, '_quest_helper_marker', None)
                    if (getattr(self, '_quest_reward_pending', False) and _marker is not None
                            and math.dist((_x, _y), _marker[:2]) < 20
                            and _now - getattr(self, '_helper_sync_logged_at', 0.0) >= 1.0):
                        self._helper_sync_logged_at = _now
                        logger.info(f'[QUEST] помощник: исходящая синхронизация pos=({_x:.2f},{_y:.2f},{_z:.2f}) '
                                    f'keys={_keys} velocity=({_vx:.3f},{_vy:.3f},{_vz:.3f}) '
                                    f'facing={_raw_facing} quaternion=({_qw:.3f},{_qx:.3f},{_qy:.3f},{_qz:.3f}) '
                                    f'channel={br_channel}')
                elif packet_id == SampID.VEHICLE_SYNC:
                    try:
                        _bs = _BSS(payload)
                        _vid = _bs.read_uint16(); _lr = _bs.read_uint16(); _ud = _bs.read_uint16(); _keys = _bs.read_uint16()
                        _qw = _bs.read_float(); _qx = _bs.read_float(); _qy = _bs.read_float(); _qz = _bs.read_float()
                        _x = _bs.read_float(); _y = _bs.read_float(); _z = _bs.read_float()
                        _vx = _bs.read_float(); _vy = _bs.read_float(); _vz = _bs.read_float()
                        _vh = _bs.read_float()
                        _ph = _bs.read_uint8(); _pa = _bs.read_uint8()
                        _rest = _bs.read_bytes(_bs.remaining_bits//8)
                        _bs2 = _BSS()
                        _bs2.write_uint16(_vid); _bs2.write_uint16(_lr); _bs2.write_uint16(_ud); _bs2.write_uint16(_keys)
                        _bs2.write_float(_qw); _bs2.write_float(_qx); _bs2.write_float(_qy); _bs2.write_float(_qz)
                        _bs2.write_float(_x); _bs2.write_float(_y); _bs2.write_float(_z)
                        _bs2.write_float(_vx); _bs2.write_float(_vy); _bs2.write_float(_vz)
                        _bs2.write_float(_vh)
                        _bs2.write_uint16(_ph); _bs2.write_uint16(_pa)
                        _bs2.write_bytes(_rest)
                        br_payload = _bs2.get_bytes()
                    except:
                        br_payload = payload
                elif packet_id == SampID.PASSENGER_SYNC:

                    _bs = _BSS(payload)
                    _vid = _bs.read_uint16()
                    _db = _bs.read_bits(2)
                    _seat = _bs.read_bits(6)
                    _add = _bs.read_bits(2)
                    _wp = _bs.read_bits(6)
                    _h = _bs.read_uint8()
                    _a = _bs.read_uint8()
                    _lr = _bs.read_uint16()
                    _ud = _bs.read_uint16()
                    _keys = _bs.read_uint16()
                    _x = _bs.read_float()
                    _y = _bs.read_float()
                    _z = _bs.read_float()
                    _bs2 = _BSS()
                    _bs2.write_uint16(_vid)
                    _bs2.write_bits(_db, 2)
                    _bs2.write_bits(_seat, 6)
                    _bs2.write_bits(_add, 2)
                    _bs2.write_bits(_wp, 6)
                    _bs2.write_uint16(_h)
                    _bs2.write_uint16(_a)
                    _bs2.write_uint16(_lr)
                    _bs2.write_uint16(_ud)
                    _bs2.write_uint16(_keys)
                    _bs2.write_float(_x)
                    _bs2.write_float(_y)
                    _bs2.write_float(_z)
                    br_payload = _bs2.get_bytes()
                br_packet_id = PACKET_ID_SAMP_TO_BR.get(packet_id)
                entries = [{"body": bytes([br_packet_id]) + br_payload,
                            "reliability": BrRel.UNRELIABLE_SEQUENCED, "ordering_channel": br_channel}]

                if packet_id == SampID.PLAYER_SYNC and len(payload) >= 6:
                    try:
                        _keys = struct.unpack_from('<H', payload, 4)[0]
                        if _keys & 1024:
                            if not getattr(self, '_last_keys_1024', False):
                                self._last_keys_1024 = True
                                _interact = BrRpcBuilder.create(BrRpc.PICKED_UP_INTERACT, struct.pack('<i', 18))
                                _body_i = BrBodyBuilder.create(BrOutID.RPC, _interact)
                                entries.append({"body": _body_i, "reliability": BrRel.RELIABLE, "ordering_channel": 0})
                                logger.info(f"SMP>BR key 1024 (keys={_keys}) -> {BrRpc.PICKED_UP_INTERACT} pickup=18")
                        else:
                            if getattr(self, '_last_keys_1024', False):
                                self._last_keys_1024 = False
                    except Exception as _ke:
                        logger.debug(f"key 1024 check failed: {_ke}")
                return entries
            except Exception as _e:
                logger.warn(f"sync convert SAMP->BR failed {packet_id}: {_e}")
        br_packet_id = PACKET_ID_SAMP_TO_BR.get(packet_id)

        if br_packet_id is None:
            logger.packet(
                "SMP>BR",
                f"{name}: no BR mapping, dropped",
            )
            return []

        logger.packet(
            "SMP>BR",
            f"{name} ({len(payload)}B payload)",
        )

        return [{
            "body": bytes([br_packet_id]) + payload,
            "reliability": br_reliability,
            "ordering_channel": br_channel,
        }]

    @staticmethod
    def _hide_quest_menu(title: str) -> bool:
        return os.environ.get("RAWT_QUEST_PROBE") == "1" and any(
            name in title.lower() for name in ("gps", "квесты", "поиск ближайших мест", "банки"))

    def _pick_quest_menu(self, title: str, info: str) -> None:
        pending = self._quest_menu_pick
        if pending is None:
            return
        kind, number, deadline = pending
        if time.monotonic() > deadline:
            self._quest_menu_pick = None
            logger.info("[QUEST] выбор пункта просрочен; ответ сервера пришёл поздно")
            return
        import re
        plain_title = re.sub(r"\{[0-9a-fA-F]{6}\}", "", title).lower()
        if (kind in ("quest", "quest-bank", "quest-next") and "квесты" not in plain_title) or (
            kind in ("gps", "gps-nearest", "gps-bank-root") and "gps" not in plain_title
        ) or (kind == "gps-nearest-child" and "поиск ближайших мест" not in plain_title) or (
            kind in ("gps-bank-child", "gps-bank-auto-child") and "банки" not in plain_title
        ):
            return
        self._quest_menu_pick = None
        scan = self._quest_bank_scan if kind == "gps-bank-auto-child" else None
        if scan is not None:
            if not scan["entries"]:
                for line in info.splitlines():
                    plain = re.sub(r"\{[0-9a-fA-F]{6}\}", "", line).strip()
                    match = re.match(r"^(\d+)\.\s*(.*)$", plain)
                    if match and "банк" in match[2].lower():
                        scan["entries"].append((int(match[1]), match[2]))
                logger.info(f"[QUEST] отделения в GPS: {scan['entries']}")
            if not scan["entries"] or scan["cursor"] >= len(scan["entries"]):
                logger.info("[QUEST] поиск банка остановлен: список отделений пуст или изменился")
                self._quest_bank_scan = None
                return
            number = scan["entries"][scan["cursor"]][0]
        for line in info.splitlines():
            plain = re.sub(r"\{[0-9a-fA-F]{6}\}", "", line).strip()
            label = plain.split("\t", 1)[0].strip()
            match = re.match(r"^(\d+)\.\s*(.*)$", label)
            if not match or (kind == "gps-nearest" and "поиск ближайших мест" not in match[2].lower()) or (
                kind == "gps-bank-root" and match[2].strip().lower() != "банки"
            ) or (
                kind == "gps-nearest-child" and number not in match[2].lower()
            ) or (kind == "quest-bank" and "банковские услуги" not in match[2].lower()) or (
                kind == "quest-next" and number not in match[2].lower()
            ) or (
                kind in ("quest", "gps", "gps-bank-child", "gps-bank-auto-child") and int(match[1]) != number):
                continue
            if kind in ("quest", "quest-bank", "quest-next") and "Выполнено" in plain:
                logger.info(f"[QUEST] already completed: {label}")
                if self._post_phase == "questcar" and "приобрести первый автомобиль" in label.lower():
                    self._post_car_quest_done = True
                    self._post_phase = "loot"
                    self._post_send_command("/reward")
                return
            if kind in ("quest", "quest-bank", "quest-next") and "Недоступно" in plain:
                logger.info(f"[QUEST] пункт {label} недоступен; выбор отменён")
                return
            selected = int(match[1])
            body = BrBodyBuilder.create(BrOutID.USER_INTERFACE_SYNC,
                                        InterfaceSyncPayloadBuilder.create(10, {"r": 1, "i": label, "l": selected - 1}))
            self._schedule_br_deferred([{"body": body, "reliability": BrRel.RELIABLE,
                                         "ordering_channel": 0}], delay=0.15)
            self._quest_dialog_close_at = 0.0
            if kind in ("quest-bank", "quest-next"):
                self._quest_bank_accept = (2, time.monotonic() + 12.0)
            if kind == "gps-nearest":
                self._quest_menu_pick = ("gps-nearest-child", number, deadline)
            elif kind == "gps-bank-root":
                next_deadline = time.monotonic() + 10.0
                if scan := getattr(self, "_quest_bank_scan", None):
                    self._quest_menu_pick = ("gps-bank-auto-child", None, next_deadline)
                    scan["deadline"] = next_deadline
                elif number is not None:
                    self._quest_menu_pick = ("gps-bank-child", number, next_deadline)
            elif kind in ("gps-nearest-child", "gps-bank-child", "gps-bank-auto-child"):
                self._quest_nav_trace_until = time.monotonic() + 5.0
                if scan is not None:
                    scan["waiting_marker"] = True
                    scan["deadline"] = time.monotonic() + 10.0
            logger.info(f"[QUEST] выбран пункт {selected}: {label}")
            return
        logger.info(f"[QUEST] пункт {number} отсутствует в ответе сервера; выбор отменён")
        if scan is not None:
            self._quest_bank_scan = None

    def _create_quest_bank_account(self, title: str, info: str) -> None:
        if os.environ.get("RAWT_BANK_AUTO") != "1" or not self._quest_bank_state:
            return
        import re
        plain = re.sub(r"\{[0-9a-fA-F]{6}\}", "", title).strip().lower()
        response = None
        if self._quest_bank_state == "menu" and plain == "банк":
            for index, line in enumerate(info.splitlines()):
                if "открыть новый счет" in line.lower():
                    response = {"r": 1, "i": "{ffffff}Открыть новый счет", "l": index}
                    self._quest_bank_state = "name"
                    break
        elif self._quest_bank_state == "name" and "создание счета" in plain:
            name = "".join(secrets.choice(string.ascii_letters + string.digits)
                           for _ in range(4 + secrets.randbelow(3)))
            self._quest_bank_name = name
            self._quest_bank_pin = None
            response = {"r": 1, "i": name, "l": -1}
            self._quest_bank_state = "complete"
            logger.info(f"[QUEST] название нового банковского счёта: {name}")
        elif self._quest_bank_state == "complete" and "счет создан" in plain:
            details = re.sub(r"\{[0-9a-fA-F]{6}\}", "", info)
            name = re.search(r'с названием:\s*"([A-Za-z0-9]+)"', details)
            pin = re.search(r"PIN-код от счета:\s*([0-9]{4,8})", details)
            if name and pin and name[1] == self._quest_bank_name:
                self._quest_bank_pin = pin[1]
            else:
                logger.warn("[QUEST] банк: не удалось подтвердить имя и PIN нового счёта")
            response = {"r": 1, "i": "", "l": -1}
            self._quest_bank_state = None
        if response is not None:
            body = BrBodyBuilder.create(BrOutID.USER_INTERFACE_SYNC,
                                        InterfaceSyncPayloadBuilder.create(10, response))
            self._schedule_br_deferred([{"body": body, "reliability": BrRel.RELIABLE,
                                         "ordering_channel": 0}], delay=0.15)
            self._quest_dialog_close_at = 0.0
            logger.info(f"[QUEST] банк: отправлен ответ этапа {plain!r}")

    def _confirm_quest_shop(self, title: str, info: str) -> None:
        kind = self._quest_shop_kind
        if (os.environ.get("RAWT_QUEST_AUTO") != "1" or self._quest_shop_confirmed or
                kind not in ("одежды", "аксессуаров") or
                f"магазин {kind}" not in title.lower()):
            return
        body = BrBodyBuilder.create(BrOutID.USER_INTERFACE_SYNC,
                                    InterfaceSyncPayloadBuilder.create(10, {"r": 1, "i": "", "l": -1}))
        self._schedule_br_deferred([{"body": body, "reliability": BrRel.RELIABLE,
                                     "ordering_channel": 0}], delay=0.75)
        self._quest_shop_confirmed = True
        self._quest_dialog_close_at = 0.0
        logger.info(f"[QUEST] магазин {kind}: подтверждаем покупку из окна сервера")

    def _buy_quest_shop_ui(self) -> None:
        if self._quest_shop_ui != 181 or self._quest_shop_selection_started:
            return
        self._quest_shop_selection_started = True
        if self._quest_shop_kind == "аксессуаров":
            # ponytail: 15 переключений взяты из лога покупки; при смене порядка товаров нужен выбор по данным UI.
            for _ in range(15):
                self._post_send_ui(181, {"cmd": 1, "direct": 1}, delay=0.18)
            self._post_send_ui(181, {"cmd": 2}, delay=0.69)
            logger.info("[QUEST] магазин аксессуаров: UI181, 15 переключений и покупка")
        else:
            self._post_send_ui(181, {"cmd": 2})
            logger.info("[QUEST] магазин одежды: покупка через UI181")

    def _post_send_ui(self, screen: int, data: dict, delay: float = 0.15) -> None:
        body = BrBodyBuilder.create(BrOutID.USER_INTERFACE_SYNC,
                                    InterfaceSyncPayloadBuilder.create(screen, data))
        self._schedule_br_deferred([{"body": body, "reliability": BrRel.RELIABLE,
                                     "ordering_channel": 0}], delay=delay)

    def _post_send_command(self, command: str, delay: float = 0.35, retry: int = 0) -> None:
        now = time.monotonic()
        if command == "/sellcar":
            delay = max(delay, 0.15)
        else:
            delay = max(delay, self._post_command_next_at - now)
            self._post_command_next_at = now + delay + 5.0
        if command in ("/reward", "/casedonate"):
            self._post_open_wait = (command, now + delay + 8.0, retry)
        body = BrBodyBuilder.create(BrOutID.RPC, BrRpcBuilder.create(
            BrRpc.SERVER_COMMAND, BrRpcBuilder.server_command_payload(command)))
        self._schedule_br_deferred([{"body": body, "reliability": BrRel.RELIABLE,
                                     "ordering_channel": 0}], delay=delay)
        logger.info(f"[POST] команда {command}")

    def _post_watchdog(self, now: float) -> None:
        wait = getattr(self, "_post_open_wait", None)
        if wait and now >= wait[1]:
            command, _, retries = wait
            if getattr(self, "_post_phase", None) not in (("loot", "final_loot") if command == "/reward" else ("case",)) and not (
                    command == "/casedonate" and self._post_phase == "final_cash_open"):
                self._post_open_wait = None
            elif retries == 0:
                self._post_send_command(command, retry=1)
                logger.info(f"[POST] нет ответа на {command}; повторяем открытие один раз")
            else:
                self._post_open_wait = None
                if self._post_phase == "final_cash_open":
                    logger.warn("[POST] итоговый баланс: UI73 не открылся; точная сумма неизвестна")
                    self._post_finish_chain()
                else:
                    self._post_phase = "error"
                    logger.info(f"[POST] нет ответа на {command} после повтора; остановлено")
        if (getattr(self, "_post_phase", None) in ("loot", "final_loot") and self._post_pending is not None
                and now - self._post_pending_since > 8):
            if self._post_claim_retries:
                self._post_phase = "error"
                logger.info(f"[POST] награда {self._post_pending} не подтвердилась после перепроверки; остановлено")
            else:
                item_id = self._post_pending
                self._post_claim_retries = 1
                self._post_pending = None
                self._post_rewards.clear()
                self._post_send_ui(74, {"c": 1})
                self._post_send_command("/reward", delay=2.5)
                logger.info(f"[POST] нет ответа на получение {item_id}; обновляем Добычу перед повтором")

    def _post_log_balance(self, action: str) -> None:
        amount = getattr(self, "_post_balance", None)
        logger.info(f"[POST] наличные после {action}: {amount} руб. (последний ответ UI127 и уведомления)"
                    if amount is not None else f"[POST] после {action}: изменение за сеанс {self._post_balance_delta:+} руб.; полный баланс неизвестен")

    def _post_next_reward(self) -> None:
        if self._post_pending is not None:
            return
        candidates = [(item_id, item) for item_id, item in self._post_rewards.items()
                      if item.get("td") != 5 or (not self._post_cars and
                          str(item.get("n", "")).strip().casefold() != "moto mxv")]
        if candidates:
            # Money first; an owned car must be sold before another vehicle reward is claimed.
            priority = {2: 0, 1: 1, 3: 2, 4: 3, 5: 4}
            item_id, item = min(candidates, key=lambda pair: priority[pair[1]["td"]])
            self._post_pending = item_id
            self._post_pending_since = time.monotonic()
            self._post_send_ui(74, {"t": 4, "id": item_id, "s": 1})
            logger.info(f"[POST] забираем награду id={item_id} name={item.get('n', '')!r}")
            return
        if any(item.get("td") == 5 and str(item.get("n", "")).strip().casefold() == "moto mxv"
               for item in self._post_rewards.values()):
            logger.info("[POST] Moto MXV оставлен в /reward: для загрузки нужна категория A")
        self._post_send_ui(74, {"c": 1})
        if self._post_phase == "final_loot":
            if not self._post_final_case_checked:
                self._post_final_case_checked = True
                self._post_phase = "case"
                self._post_send_command("/casedonate", delay=2.5)
                logger.info("[POST] повторно проверяем кейсы перед завершением")
                return
            self._post_phase = "final_cash_open"
            self._post_send_command("/casedonate", delay=1.0)
            logger.info("[POST] финальные награды собраны; запрашиваем итоговый баланс")
            return
        if self._post_cars and not self._post_car_quest_done:
            self._post_phase = "questcar"
            self._quest_menu_pick = ("quest-next", "приобрести первый автомобиль",
                                     time.monotonic() + 12.0)
            self._post_send_command("/quest")
            return
        if self._post_cases_checked:
            self._post_after_cash(True)
            return
        self._post_phase = "case"
        self._post_send_command("/casedonate")

    def _post_finish_cases(self) -> None:
        self._post_cases_checked = True
        self._post_phase = "cash_wait"
        self._post_cash_since = time.monotonic()
        self._post_cash_ui73_closed = False
        self._post_send_ui(73, {"d": 1, "t": 4}, delay=0.9)
        logger.info("[POST] запрашиваем точные наличные через открытый UI73")

    def _post_after_cash(self, received: bool) -> None:
        if not received and not self._post_cash_ui73_closed:
            self._post_send_ui(73, {"t": 6})
        if self._post_need_loot:
            self._post_need_loot = False
            self._post_phase = "loot"
            self._post_send_command("/reward", delay=1.5)
            logger.info("[POST] кейсы открыты; забираем их случайные награды из Добычи")
            return
        if not self._post_cars:
            if self._post_car_quest_done:
                self._post_phase = "final_loot"
                self._post_send_command("/reward", delay=1.0)
                logger.info("[POST] машины проданы; повторно проверяем рубли, BC и опыт в /reward")
            else:
                self._post_phase = "final_cash_open"
                self._post_send_command("/casedonate")
                logger.info("[POST] все операции завершены; открываем UI73 для итогового баланса")
            return
        self._post_phase = "parking"
        logger.info(f"[POST] ready cars={__import__('json').dumps(self._post_cars, ensure_ascii=False)}")

    def _post_finish_chain(self) -> None:
        if self._post_phase in ("done", "no_car"):
            return
        self._post_phase = "done" if self._post_car_quest_done else "no_car"
        destination = os.environ.get("RAWT_BANK_DESTINATION", "")
        if self._post_car_quest_done and destination:
            if (not re.fullmatch(r"[0-9]{1,8}", destination) or
                    not isinstance(self._post_balance, int) or not self._quest_bank_pin):
                self._transfer_state = "error"
                logger.warn("[TRANSFER] error: номер получателя, наличные или PIN созданного счёта неизвестны")
            elif self._post_balance < 100:
                self._transfer_state = "done"
                logger.info("[TRANSFER] skipped: наличных меньше 100 рублей")
            elif self._post_balance > 10_000_000:
                self._transfer_state = "error"
                logger.warn("[TRANSFER] error: пополнение свыше лимита 10 млн требует отдельной операции")
            else:
                self._transfer_state = "bank"
                self._transfer_cash = self._post_balance
                self._transfer_due = 0.0  # Маршрут до банка может занять больше времени.
                logger.info(f"[TRANSFER] ready cash={self._post_balance} destination={destination}")
        logger.info("[POST] все доступные машины проданы; цепочка завершена" if self._post_car_quest_done
                    else "[POST] кейсы закончились, подходящий автомобиль не выпал; квест и продажа остановлены")

    def _transfer_dialog(self, title: str, info: str) -> None:
        state = self._transfer_state
        if state in (None, "done", "error"):
            return
        plain_title = re.sub(r"\{[0-9a-fA-F]{6}\}", "", title).strip().casefold()
        plain_info = re.sub(r"\{[0-9a-fA-F]{6}\}", "", info)
        destination = os.environ["RAWT_BANK_DESTINATION"]
        response = None
        next_state = None

        def row_containing(needle):
            for index, line in enumerate(info.splitlines()):
                label = re.sub(r"\{[0-9a-fA-F]{6}\}", "", line).strip()
                if needle in label.casefold():
                    return {"r": 1, "i": label, "l": index}
            return None

        if state == "bank" and plain_title == "банк":
            response, next_state = row_containing("мои счета"), "accounts"
        elif state == "accounts" and plain_title == "ваши счета":
            for index, line in enumerate(plain_info.splitlines()):
                match = re.search(r"^\s*" + re.escape(self._quest_bank_name or "") +
                                  r"\s*-\s*№\s*(\d{1,8})\s*$", line)
                if match:
                    self._transfer_source = match[1]
                    response = {"r": 1, "i": line.strip(), "l": index}
                    next_state = "pin"
                    break
            if self._transfer_source == destination:
                response = None
                self._transfer_state = "error"
                logger.warn("[TRANSFER] error: счёт получателя совпадает со счётом отправителя")
                return
        elif state == "pin" and "авторизация" in plain_title and "pin-код" in plain_info.casefold():
            response, next_state = {"r": 1, "i": self._quest_bank_pin, "l": -1}, "operations_deposit"
        elif state == "operations_deposit" and "операции" in plain_title:
            response, next_state = row_containing("положить денежные средства на счет"), "deposit"
        elif state == "deposit" and "положить средства" in plain_title:
            response, next_state = {"r": 1, "i": str(self._transfer_cash), "l": -1}, "deposit_result"
        elif state == "deposit_result" and "операция выполнена" in plain_title:
            if (self._transfer_source not in plain_info or
                    not re.search(r"Вы положили на счет:\s*" + str(self._transfer_cash), plain_info)):
                self._transfer_state = "error"
                logger.warn("[TRANSFER] error: пополнение не подтверждено сервером")
                return
            response, next_state = {"r": 1, "i": "", "l": -1}, "operations_info"
        elif state == "operations_info" and "операции" in plain_title:
            response, next_state = row_containing("информация о банковском счете"), "info"
        elif state == "info" and "информация" in plain_title:
            match = re.search(r"Состояние счета:\s*([\d ]+)\s*руб", plain_info)
            if not match:
                self._transfer_state = "error"
                logger.warn("[TRANSFER] error: банк не сообщил доступный баланс")
                return
            self._transfer_amount = int(match[1].replace(" ", ""))
            if not 100 <= self._transfer_amount <= 10_000_000:
                self._transfer_state = "error"
                logger.warn(f"[TRANSFER] error: неподходящий баланс счёта {self._transfer_amount}")
                return
            response, next_state = {"r": 1, "i": "", "l": -1}, "operations_transfer"
        elif state == "operations_transfer" and "операции" in plain_title:
            response, next_state = row_containing("перевести денежные средства на другой счет"), "recipient"
        elif state == "recipient" and "перевод средств" in plain_title and "номер счета" in plain_info.casefold():
            response, next_state = {"r": 1, "i": destination, "l": -1}, "amount"
        elif state == "amount" and "перевод средств" in plain_title:
            match = re.search(r"Номер счета получателя:\s*(\d{1,8})", plain_info)
            if not match or match[1] != destination or "Имя получателя:" not in plain_info:
                self._transfer_state = "error"
                logger.warn("[TRANSFER] error: сервер показал другой счёт получателя")
                return
            response, next_state = {"r": 1, "i": str(self._transfer_amount), "l": -1}, "result"
        elif state == "result" and "операция выполнена" in plain_title:
            match = re.search(r"Номер счета получателя:\s*(\d{1,8})", plain_info)
            if match and match[1] == destination and "успешно перевели" in plain_info:
                self._transfer_state = "done"
                self._transfer_due = 0.0
                logger.info(f"[TRANSFER] success amount={self._transfer_amount} destination={destination}")
            else:
                self._transfer_state = "error"
                logger.warn("[TRANSFER] error: итоговый ответ сервера не подтвердил перевод")
            return
        if response is not None:
            self._post_send_ui(10, response)
            self._quest_dialog_close_at = 0.0
            self._transfer_state = next_state
            self._transfer_due = time.monotonic() + 20.0
            logger.info(f"[TRANSFER] step={next_state}")

    def _post_confirm_load(self) -> None:
        if self._post_phase != "load_wait":
            return
        self._post_phase = "sell_wait"
        self._post_send_command("/sellcar", delay=2.0)
        logger.info(f"[POST] {self._post_parking_car}: оплата загрузки подтверждена")

    def _post_confirm_sale(self, message: str) -> None:
        if self._post_phase != "sell_confirm" or not self._post_parking_car:
            return
        chat_sale = re.search(r"Вы продали личное транспортное средство: '([^']+)' за (\d+) рублей", message)
        if chat_sale:
            if chat_sale[1].casefold() != self._post_parking_car.casefold():
                return
            # The cash notification can be absent; the prior balance is then stale.
            self._post_balance = None
        elif not ("Вы получили" in message and "рублей" in message):
            return
        car = self._post_parking_car
        self._post_cars.remove(car)
        self._post_parking_car = None
        self._post_phase = "loot"
        self._post_reward_after_sale = True
        self._post_reward_retry = False
        logger.info(f"[POST] продана {car}: {message}")
        self._post_log_balance("продажи машины")
        self._post_send_command("/reward", delay=2.5)

    def _post_ui(self, screen: int, data: dict) -> None:
        phase = getattr(self, "_post_phase", None)
        if screen == 73 and phase in ("cash_wait", "final_cash_wait") and data.get("c") == 1:
            self._post_cash_ui73_closed = True
            logger.info("[POST] сервер закрыл UI73 после запроса наличных")
            return
        if screen == 127 and phase in ("cash_wait", "final_cash_wait") and data.get("o") == 1:
            self._post_send_ui(127, {"c": 1}, delay=1.8)
            logger.info("[POST] UI127 получен; закрытие UI127 c=1 поставлено в очередь")
            if not isinstance(data.get("rub"), int):
                logger.warn("[POST] UI127 открылся без rub; продолжаем без точного баланса")
            if phase == "final_cash_wait":
                logger.info(f"[POST] итоговый баланс: {data['rub']} руб. (ответ сервера)" if isinstance(data.get("rub"), int)
                            else "[POST] итоговый баланс: неизвестен (UI127 без rub)")
                self._post_finish_chain()
            else:
                self._post_after_cash(True)
            return
        if screen == 73 and phase == "final_cash_open" and data.get("o") == 1:
            self._post_open_wait = None
            self._post_phase = "final_cash_wait"
            self._post_cash_since = time.monotonic()
            self._post_cash_ui73_closed = False
            self._post_send_ui(73, {"d": 1, "t": 4}, delay=0.9)
            logger.info("[POST] итоговый баланс: запрошен UI127 через UI73")
            return
        if screen == 13:
            message = str(data.get("i", ""))
            if phase in ("parking_menu", "parking_option", "load_wait") and (
                    "подождите" in message.lower() or "не флудите" in message.lower()):
                self._post_phase = "parking"
                logger.info(f"[POST] парковка: сервер просит подождать: {message}")
                return
            change = re.search(r"Вы (получили|потратили) (\d+) рублей", message)
            if change:
                delta = int(change[2]) * (1 if change[1] == "получили" else -1)
                self._post_balance_delta += delta
                if self._post_balance is not None:
                    self._post_balance += delta
                    logger.info(f"[QUEST] наличные: {self._post_balance} руб. (расчёт после UI127)")
                else:
                    logger.info(f"[QUEST] изменение наличных: {self._post_balance_delta:+} руб. за сеанс; полный баланс неизвестен")
            if message == "Интерфейс уже открыт." and (self._post_reward_after_sale or phase == "final_loot"):
                if not self._post_reward_retry:
                    self._post_reward_retry = True
                    self._post_send_command("/reward", delay=2.5)
                    logger.info("[POST] интерфейс продажи ещё открыт; повторяем /reward после паузы")
                else:
                    self._post_phase = "error"
                    logger.info("[POST] /reward отклонён после продажи дважды; остановлено")
                return
        if phase == "load_wait" and screen == 13 and "Вы потратили" in str(data.get("i", "")) \
                and "рублей" in str(data.get("i", "")):
            self._post_confirm_load()
            return
        if screen == 13 and phase == "sell_confirm":
            self._post_confirm_sale(str(data.get("i", "")))
            return
        if phase is None or phase in ("no_car", "parking", "parking_menu", "parking_option", "sell_wait", "sell_confirm"):
            return
        if screen == 74 and phase in ("loot", "final_loot"):
            if data.get("o") == 1 and isinstance(data.get("pr"), list):
                self._post_open_wait = None
                self._post_reward_after_sale = False
                # UI74 td: EXP, rubles, donate, case, vehicle. Leave all other loot untouched.
                self._post_rewards = {item["id"]: item for item in data["pr"]
                                      if isinstance(item, dict) and isinstance(item.get("id"), int)
                                      and item.get("st") == 1 and item.get("td") in ((1, 2, 3) if phase == "final_loot" else (1, 2, 3, 4, 5))}
                logger.info(f"[POST] добыча: {[(i.get('id'), i.get('n'), i.get('td')) for i in self._post_rewards.values()]}")
                self._post_next_reward()
            elif data.get("t") == 4 and data.get("id") == self._post_pending:
                item = self._post_rewards.pop(self._post_pending, {})
                if data.get("s") != 1:
                    self._post_phase = "error"
                    logger.info(f"[POST] сервер отклонил награду {self._post_pending}: {data}")
                    return
                if item.get("td") == 5 and item.get("n"):
                    self._post_cars.append(item["n"])
                elif item.get("td") == 4:
                    self._post_cases_checked = False
                self._post_log_balance(f"получения {item.get('n', 'награды')}")
                self._post_pending = None
                self._post_claim_retries = 0
                self._post_next_reward()
            return
        if screen == 73 and phase == "case":
            self._post_open_wait = None
            if isinstance(data.get("cc"), list):
                self._post_case_count = sum(max(0, int(item.get("cot", 0))) for item in data["cc"]
                                            if isinstance(item, dict) and item.get("id") == 2)
            if data.get("t") == 7 and self._post_bonus_pending:
                self._post_bonus_pending = False
                if data.get("s") != 1:
                    self._post_phase = "error"
                    logger.info(f"[POST] сервер отклонил бонусный кейс: {data}")
                else:
                    self._post_need_loot = True
                    if self._post_case_count:
                        self._post_send_ui(73, {"cs": 2, "t": 1}, delay=0.8)
                    else:
                        self._post_finish_cases()
                return
            bonus_ready = (data.get("bcc", 0) >= 5 and isinstance(data.get("cb"), list)
                           and any(item.get("id") == 5 and item.get("state") == 2
                                   for item in data["cb"] if isinstance(item, dict)))
            if bonus_ready and not self._post_bonus_pending and (data.get("o") == 1 or data.get("t") in (1, 3)):
                self._post_bonus_pending = True
                if data.get("t") == 3:
                    self._post_need_loot = True
                    self._post_log_balance("открытия кейса")
                self._post_send_ui(73, {"b": 5, "t": 7}, delay=0.8)
                logger.info("[POST] пятый кейс открыт; забираем бонусный кейс")
                return
            if data.get("o") == 1:
                if self._post_case_count:
                    self._post_send_ui(73, {"cs": 2, "t": 1})
                else:
                    self._post_finish_cases()
            elif data.get("t") == 1:
                self._post_send_ui(73, {"cs": 2, "t": 2, "type": 1})
            elif data.get("t") == 2 and data.get("s") == 1 and isinstance(data.get("pr"), list):
                prizes = data["pr"]
                if not prizes or self._post_case_opened >= 50:
                    self._post_phase = "error"
                    logger.info("[POST] результат кейса пуст или достигнут лимит 50; остановлено")
                else:
                    self._post_case_opened += 1
                    self._post_send_ui(73, {"bt1": prizes, "t": 3}, delay=5.0)
            elif data.get("t") == 3 and isinstance(data.get("cc"), list):
                self._post_need_loot = True
                self._post_log_balance("открытия кейса")
                if self._post_case_count:
                    self._post_send_ui(73, {"cs": 2, "t": 2, "type": 1}, delay=0.8)
                else:
                    self._post_finish_cases()
            return
        if screen == 31 and phase == "questcar" and data.get("h") == "Задание выполнено":
            self._post_car_quest_done = True
            self._post_log_balance("автомобильного задания")
            self._post_phase = "loot"
            self._post_rewards.clear()
            self._post_pending = None
            self._post_send_ui(31, {"c": 1})
            self._post_send_command("/reward")
            logger.info("[POST] автомобильный квест выполнен; забираем награду")

    def _post_dialog(self, title: str, info: str) -> None:
        phase = getattr(self, "_post_phase", None)
        if phase not in ("parking_menu", "parking_option", "sell_wait"):
            return
        import re
        plain_title = re.sub(r"\{[0-9a-fA-F]{6}\}", "", title).lower()
        plain_info = re.sub(r"\{[0-9a-fA-F]{6}\}", "", info)
        response = None
        if phase == "parking_menu" and "управление транспортом" in plain_title:
            matches = [(index, line.split("\t", 1)[0].strip())
                       for index, line in enumerate(plain_info.splitlines())
                       if self._post_parking_car.lower() in line.lower()]
            if not matches:
                self._post_phase = "error"
                logger.info(f"[POST] машина {self._post_parking_car!r} не найдена на парковке: {plain_info[:600]!r}")
                return
            # ponytail: identical models use the first parking row; bind a garage slot ID if existing cars must be preserved.
            index, label = matches[0]
            response = {"r": 1, "i": label, "l": index - 1}
            self._post_phase = "parking_option"
        elif phase == "parking_option" and "загрузить транспорт на этой парковке" in plain_info.lower():
            for index, line in enumerate(plain_info.splitlines()):
                label = line.strip()
                if "загрузить транспорт на этой парковке" in label.lower():
                    response = {"r": 1, "i": label, "l": index}
                    self._post_phase = "load_wait"
                    break
        elif phase == "sell_wait" and "продажа транспорта" in plain_title:
            if self._post_parking_car.lower() not in plain_info.lower():
                self._post_phase = "error"
                logger.info("[POST] подтверждение продажи не совпало с загруженной машиной; остановлено")
                return
            response = {"r": 1, "i": "", "l": -1}
            self._post_phase = "sell_confirm"
        if response is not None:
            self._post_send_ui(10, response, delay=1.0 if phase == "sell_wait" else 0.15)
            self._quest_dialog_close_at = 0.0
            logger.info(f"[POST] парковка: {phase} -> {self._post_phase}, car={self._post_parking_car!r}")

    def _record_bank_marker(self, x: float, y: float, z: float, icon_type: int) -> None:
        scan = getattr(self, "_quest_bank_scan", None)
        if not scan or not scan["waiting_marker"] or icon_type != 85:
            return
        if not all(math.isfinite(value) and abs(value) < 10000 for value in (x, y, z)):
            return
        scan["waiting_marker"] = False
        number, name = scan["entries"][scan["cursor"]]
        distance = math.dist(scan["origin"][:2], (x, y))
        if scan["mode"] == "choose":
            logger.info(f"[QUEST] выбран ближайший банк {number}: {name} xyz=({x:.2f},{y:.2f},{z:.2f}) расстояние={distance:.1f} м")
            self._quest_bank_scan = None
            return
        scan["results"].append((number, name, (x, y, z), distance))
        logger.info(f"[QUEST] банк {number}: {name} xyz=({x:.2f},{y:.2f},{z:.2f}) расстояние={distance:.1f} м")
        scan["cursor"] += 1
        if scan["cursor"] == len(scan["entries"]):
            candidates = scan["results"]
            if not candidates:
                logger.info("[QUEST] GPS не вернул ни одного банка")
                self._quest_bank_scan = None
                return
            nearest = min(candidates, key=lambda item: item[3])
            logger.info(f"[QUEST] сравнение банков завершено: ближайший №{nearest[0]} {nearest[1]} ({nearest[3]:.1f} м)")
            if nearest[0] == number:
                logger.info(f"[QUEST] выбран ближайший банк {number}: {name} xyz=({x:.2f},{y:.2f},{z:.2f}) расстояние={distance:.1f} м")
                self._quest_bank_scan = None
                return
            scan["mode"] = "choose"
            scan["cursor"] = next(i for i, entry in enumerate(scan["entries"]) if entry[0] == nearest[0])
        now = time.monotonic()
        scan["deadline"] = now + 10.0
        self._quest_menu_pick = ("gps-bank-root", None, now + 10.0)
        body = BrRpcBuilder.rpc_body(BrRpcBuilder.create(
            BrRpc.SERVER_COMMAND, BrRpcBuilder.server_command_payload("/gps")))
        self._schedule_br_deferred([{"body": body, "reliability": BrRel.RELIABLE,
                                     "ordering_channel": 0}], delay=2.0)

    def _quest_wait_notice(self, message: str) -> None:
        scan = getattr(self, "_quest_bank_scan", None)
        if not scan or scan.get("retry_at") or not any(word in message.casefold() for word in (
                "не флудите", "подождите", "подождать", "слишком часто", "попробуйте позже",
                "повторите попытку позже", "ожидайте")):
            return
        retries = scan.get("wait_retries", 0) + 1
        if retries > 3:
            logger.info(f"[QUEST] поиск банка остановлен после трёх ожиданий сервера: {message}")
            self._quest_bank_scan = None
            self._quest_menu_pick = None
            return
        now = time.monotonic()
        scan["wait_retries"] = retries
        scan["waiting_marker"] = False
        scan["retry_at"] = now + 5.0 + 3.0 * (retries - 1)
        scan["deadline"] = scan["retry_at"] + 10.0
        self._quest_menu_pick = None
        logger.info(f"[QUEST] сервер просит подождать: {message}; повтор банка {scan['cursor'] + 1} "
                    f"через {scan['retry_at'] - now:.0f} с ({retries}/3)")

    def _translate_samp_rpc(
        self,
        rpc_frame: bytes,
        br_reliability: int,
        br_channel: int,
    ) -> list[dict]:
        parsed = samp_parsers.read_rpc(rpc_frame)

        if parsed is None:
            logger.warn("bad samp RPC frame")
            return []

        samp_rpc_id = parsed["rpc_id"]
        rpc_payload = parsed["payload"]
        samp_name = self._samp_rpc_name(samp_rpc_id)

        if self._emit("OnRpcSAMPReceive", samp_rpc_id, rpc_payload):
            return []

        if samp_rpc_id == SampRpc.REQUEST_CLASS:
            self._queue_samp_class_response()
            logger.debug('SAMP RequestClass -> queued local server response')
            return []

        payload_bitlen = parsed['payload_bitlen']
        try:
            if samp_rpc_id in (SampRpc.SPAWN, SampRpc.REQUEST_SPAWN,
                                  SampRpc.UPDATE_SCORES_PINGS_IPS):
                if payload_bitlen:
                    raise ValueError('client RPC must have an empty payload')
                if samp_rpc_id == SampRpc.SPAWN:
                    rpc_payload = BrRpcBuilder.spawn_payload()
                elif samp_rpc_id == SampRpc.REQUEST_SPAWN:
                    rpc_payload = BrRpcBuilder.request_spawn_payload()
            elif samp_rpc_id in (SampRpc.CHAT, SampRpc.SERVER_COMMAND):
                prefix = 1 if samp_rpc_id == SampRpc.CHAT else 4
                if len(rpc_payload) < prefix or payload_bitlen != len(rpc_payload) * 8:
                    raise ValueError('truncated text RPC')
                length = int.from_bytes(rpc_payload[:prefix], 'little')
                if len(rpc_payload) != prefix + length:
                    raise ValueError('invalid text RPC length')
                text = rpc_payload[prefix:].decode('cp1251')
                if text.startswith('/'):
                    _cmd = text[1:].split(' ', 1)[0].strip().lower() if len(text) > 1 else ''
                    if self._emit("OnCommand", _cmd, text):
                        return []
                if text.strip().lower() == "/questchain":
                    if not self._auth_state['auth_completed']:
                        return []
                    os.environ["RAWT_QUEST_PROBE"] = "1"
                    os.environ["RAWT_BANK_AUTO"] = "1"
                    os.environ["RAWT_QUEST_AUTO"] = "1"
                    logger.info("[QUEST] цепочка заданий включена после автосюжета")
                    return []
                if text.startswith("/postsale "):
                    if os.environ.get("RAWT_QUEST_AUTO") == "1":
                        self._post_confirm_sale(text[len("/postsale "):])
                    return []
                if os.environ.get("RAWT_QUEST_PROBE") == "1" and text.lower() in ("/quest", "/gps"):
                    self._quest_menu_pick = None
                    self._quest_bank_scan = None
                if os.environ.get("RAWT_QUEST_PROBE") == "1" and text.strip().lower() == "/questbank":
                    if os.environ.get("RAWT_BANK_AUTO") != "1" or not self._auth_state['auth_completed']:
                        logger.info("[QUEST] банковский квест: режим выключен или авторизация не завершена")
                        return []
                    foot = getattr(self, "_last_onfoot_sync", None)
                    if foot is None or time.monotonic() - foot[0] > 3.0:
                        logger.info("[QUEST] банковский квест: нет свежей пешей синхронизации у помощника")
                        return []
                    self._quest_menu_pick = ("quest-bank", None, time.monotonic() + 10.0)
                    interact = BrRpcBuilder.create(BrRpc.PICKED_UP_INTERACT, struct.pack('<i', 18))
                    logger.info(f"[QUEST] банковский квест: взаимодействие с помощником RPC 413/18 у {foot[1:4]}")
                    return [{"body": BrBodyBuilder.create(BrOutID.RPC, interact),
                             "reliability": BrRel.RELIABLE, "ordering_channel": 0,
                             "trace_helper": True}]
                if os.environ.get("RAWT_QUEST_AUTO") == "1" and text.strip().lower() == "/rewardauto":
                    if not self._auth_state['auth_completed']:
                        return []
                    self._post_phase = "loot"
                    self._post_rewards.clear()
                    self._post_pending = None
                    self._post_cars.clear()
                    self._post_case_count = self._post_case_opened = 0
                    self._post_bonus_pending = False
                    self._post_cases_checked = False
                    self._post_final_case_checked = False
                    self._post_need_loot = False
                    self._post_open_wait = None
                    self._post_claim_retries = 0
                    self._post_car_quest_done = False
                    text = "/reward"
                    logger.info("[POST] начинаем сбор наград после аксессуара")
                if os.environ.get("RAWT_QUEST_AUTO") == "1" and text.lower().startswith(("/parkload ", "/parkretry ")):
                    parts = text.split()
                    retry = parts[0].lower() == "/parkretry"
                    allowed = ((self._post_phase in ("parking_menu", "parking_option", "load_wait", "sell_wait", "sell_confirm")
                                and self._post_parking_car == self._post_cars[0]) if retry and self._post_cars
                               else self._post_phase == "parking" and not retry)
                    if (not allowed or len(parts) != 2 or not parts[1].isdigit()
                            or not self._post_cars or not self._auth_state['auth_completed']):
                        logger.info("[POST] загрузка с парковки отклонена: нет машины или ID")
                        return []
                    self._post_parking_car = self._post_cars[0]
                    self._post_phase = "parking_menu"
                    pickup = BrRpcBuilder.create(BrRpc.PICKED_UP_PICKUP, struct.pack('<i', int(parts[1])))
                    logger.info(f"[POST] парковка: {'повтор пикапа' if retry else 'пикап'} {parts[1]}, ждём {self._post_parking_car!r}")
                    return [{"body": BrBodyBuilder.create(BrOutID.RPC, pickup),
                             "reliability": BrRel.RELIABLE, "ordering_channel": 0}]
                if os.environ.get("RAWT_QUEST_PROBE") == "1" and text.strip().lower() in (
                        "/questskin", "/questshop"):
                    if os.environ.get("RAWT_QUEST_AUTO") != "1" or not self._auth_state['auth_completed']:
                        logger.info("[QUEST] следующие задания: режим выключен или авторизация не завершена")
                        return []
                    wanted = {"/questskin": "покупка скина", "/questshop": "шоппинг"}[text.strip().lower()]
                    self._quest_menu_pick = ("quest-next", wanted, time.monotonic() + 10.0)
                    text = "/quest"
                if text.strip().lower() == "/questhelper":
                    foot = getattr(self, "_last_onfoot_sync", None)
                    marker = self._quest_helper_marker
                    if ((os.environ.get("RAWT_BANK_AUTO") != "1" and
                         os.environ.get("RAWT_QUEST_AUTO") != "1") or not self._auth_state['auth_completed']
                            or not self._quest_reward_pending or marker is None or foot is None
                            or time.monotonic() - foot[0] > 3.0
                            or math.dist(foot[1:3], marker[:2]) > 12.0):
                        logger.info("[QUEST] помощник: взаимодействие отменено, нет свежей цели или персонаж далеко")
                        return []
                    interact = BrRpcBuilder.create(BrRpc.PICKED_UP_INTERACT, struct.pack('<i', 18))
                    logger.info(f"[QUEST] помощник: отправлен RPC 413, ID 18 у {foot[1:4]}")
                    return [{"body": BrBodyBuilder.create(BrOutID.RPC, interact),
                             "reliability": BrRel.RELIABLE, "ordering_channel": 0,
                             "trace_helper": True}]
                if text.strip().lower() in ("/questbuy", "/questexit"):
                    command = text.strip().lower()
                    foot = getattr(self, "_last_onfoot_sync", None)
                    item = 764 if command == "/questbuy" else 765
                    if (os.environ.get("RAWT_QUEST_AUTO") != "1" or not self._auth_state['auth_completed']
                            or self._quest_shop_kind is None or foot is None
                             or time.monotonic() - foot[0] > 3.0 or foot[3] < 1000):
                        logger.info(f"[QUEST] {command}: нет активного магазина")
                        return []
                    if command == "/questbuy" and (self._quest_shop_selection_started or self._quest_shop_confirmed):
                        return []
                    if command == "/questbuy" and self._quest_shop_ui == 181:
                        self._buy_quest_shop_ui()
                        return []
                    if command == "/questexit" and self._quest_shop_ui == 181:
                        self._post_send_ui(181, {"c": 1})
                        self._quest_shop_ui = 0
                        logger.info("[QUEST] закрываем UI181 магазина")
                        return []
                    if (command == "/questbuy" and self._quest_shop_ui == 112
                            and not self._quest_shop_open_requested):
                        # ponytail: IDs 959/955 подтверждены ручным логом; для новых магазинов нужны данные пикапов UI112.
                        pickup_id = 959 if self._quest_shop_kind == "одежды" else 955
                        self._quest_shop_open_requested = True
                        pickup = BrRpcBuilder.create(BrRpc.PICKED_UP_PICKUP, struct.pack('<i', pickup_id))
                        logger.info(f"[QUEST] магазин {self._quest_shop_kind}: открываем UI181 через пикап {pickup_id}")
                        return [{"body": BrBodyBuilder.create(BrOutID.RPC, pickup),
                                 "reliability": BrRel.RELIABLE, "ordering_channel": 0}]
                    if command == "/questbuy" and self._quest_shop_open_requested:
                        return []
                    if item not in self._br_textdraws:
                        logger.info(f"[QUEST] {command}: нет интерфейса магазина или кнопки {item}")
                        return []
                    if command == "/questbuy" and self._quest_shop_kind == "аксессуаров":
                        if self._quest_shop_selection_started:
                            return []
                        if 773 not in self._br_textdraws:
                            logger.info("[QUEST] магазин аксессуаров: кнопка вправо 773 отсутствует")
                            return []
                        self._quest_shop_selection_started = True
                        # ponytail: timing and 13 clicks match the phone log; identify items if the shop order changes.
                        for index in range(13):
                            next_click = BrRpcBuilder.create(BrRpc.CICK_TEXTDRAW, struct.pack('<H', 773))
                            self._schedule_br_deferred([{"body": BrBodyBuilder.create(BrOutID.RPC, next_click),
                                                         "reliability": BrRel.RELIABLE,
                                                         "ordering_channel": 0}],
                                                       delay=0.18 if index == 0 else (1.8 if index == 12 else 0.16))
                        buy_click = BrRpcBuilder.create(BrRpc.CICK_TEXTDRAW, struct.pack('<H', 764))
                        self._schedule_br_deferred([{"body": BrBodyBuilder.create(BrOutID.RPC, buy_click),
                                                     "reliability": BrRel.RELIABLE,
                                                     "ordering_channel": 0}], delay=0.58)
                        logger.info("[QUEST] магазин аксессуаров: 13 переключений вправо, затем покупка")
                        return []
                    click = BrRpcBuilder.create(BrRpc.CICK_TEXTDRAW, struct.pack('<H', item))
                    logger.info(f"[QUEST] {command}: кнопка {item} в интерьере")
                    return [{"body": BrBodyBuilder.create(BrOutID.RPC, click),
                             "reliability": BrRel.RELIABLE, "ordering_channel": 0}]
                if os.environ.get("RAWT_QUEST_PROBE") == "1" and text.strip().lower() in ("/gpsbankauto", "/gpsbankready"):
                    if text.strip().lower() == "/gpsbankready" and os.environ.get("RAWT_BANK_AUTO") != "1":
                        logger.info("[QUEST] автобанк выключен")
                        return []
                    foot = getattr(self, "_last_onfoot_sync", None)
                    now = time.monotonic()
                    if not self._auth_state['auth_completed'] or not foot or now - foot[0] > 3.0:
                        logger.info("[QUEST] поиск банка отменён: нет свежих координат пешего персонажа")
                        return []
                    self._quest_bank_scan = {"origin": foot[1:4], "entries": [], "cursor": 0,
                                             "results": [], "mode": "collect", "waiting_marker": False,
                                             "deadline": now + 10.0}
                    self._quest_menu_pick = ("gps-bank-root", None, now + 10.0)
                    logger.info(f"[QUEST] поиск ближайшего отделения от {foot[1:4]}")
                    text = "/gps"
                if os.environ.get("RAWT_QUEST_PROBE") == "1" and text.split(" ", 1)[0].lower() == "/gpsnearest":
                    names = {"одежда": "найти ближайший магазин одежды", "clothes": "найти ближайший магазин одежды",
                             "аксессуары": "найти ближайший магазин аксессуаров", "accessories": "найти ближайший магазин аксессуаров",
                             "парковка": "найти ближайшую парковку", "parking": "найти ближайшую парковку"}
                    parts = text.lower().split()
                    if not self._auth_state['auth_completed'] or len(parts) != 2 or parts[1] not in names:
                        logger.info(f"[QUEST] неверное ближайшее место: {text!r}")
                        return []
                    self._quest_menu_pick = ("gps-nearest", names[parts[1]], time.monotonic() + 10.0)
                    text = "/gps"
                if os.environ.get("RAWT_QUEST_PROBE") == "1" and text.split(" ", 1)[0].lower() in ("/gpsbanks", "/gpsbank"):
                    parts = text.lower().split()
                    is_list = parts[0] == "/gpsbanks" and len(parts) == 1
                    is_pick = parts[0] == "/gpsbank" and len(parts) == 2 and parts[1].isdigit() and 1 <= int(parts[1]) <= 100
                    if not self._auth_state['auth_completed'] or not (is_list or is_pick):
                        logger.info(f"[QUEST] неверный выбор банка: {text!r}")
                        return []
                    self._quest_bank_scan = None
                    self._quest_menu_pick = ("gps-bank-root", int(parts[1]) if is_pick else None,
                                             time.monotonic() + 10.0)
                    text = "/gps"
                if os.environ.get("RAWT_QUEST_PROBE") == "1" and text.split(" ", 1)[0].lower() in ("/questpick", "/gpspick"):
                    parts = text.split()
                    if not self._auth_state['auth_completed'] or len(parts) != 2 or not parts[1].isdigit() or not 1 <= int(parts[1]) <= 100:
                        logger.info(f"[QUEST] неверный выбор пункта: {text!r}")
                        return []
                    kind = "quest" if parts[0].lower() == "/questpick" else "gps"
                    self._quest_menu_pick = (kind, int(parts[1]), time.monotonic() + 10.0)
                    text = "/quest" if kind == "quest" else "/gps"
                if text.strip().lower() == '/y':
                    _call = getattr(self, '_last_call', None)
                    if _call is not None:
                        import json as _js_y
                        _jb_y = _js_y.dumps({'t': int(_call.get('t', 2)), 'b': 1}, separators=(',', ':')).encode('utf-8')
                        from core.bitstream import BitStream as _BSy
                        from br_side.packets import BrBodyBuilder as _BBBy
                        from br_side.constants import OutgoingPacketID as _BOy
                        _bsy = _BSy()
                        _bsy.write_uint16(65)
                        _bsy.write_uint32(len(_jb_y))
                        _bsy.write_bytes(_jb_y)
                        _body_y = _BBBy.create(_BOy.USER_INTERFACE_SYNC, _bsy.get_bytes())
                        logger.info("SMP>BR /y -> call accept")
                        self._last_call = None
                        return [{"body": _body_y, "reliability": br_reliability, "ordering_channel": br_channel}]
                build = (BrRpcBuilder.chat_payload if prefix == 1
                         else BrRpcBuilder.server_command_payload)
                rpc_payload = build(text)
                payload_bitlen = len(rpc_payload) * 8
            elif samp_rpc_id in (SampRpc.DEATH, SampRpc.PICKED_UP_PICKUP,
                                 SampRpc.ENTER_VEHICLE, SampRpc.EXIT_VEHICLE):
                size = {SampRpc.DEATH: 3, SampRpc.PICKED_UP_PICKUP: 4,
                        SampRpc.ENTER_VEHICLE: 3, SampRpc.EXIT_VEHICLE: 2}[samp_rpc_id]
                if payload_bitlen != size * 8:
                    raise ValueError('invalid client RPC size')
        except (ValueError, UnicodeError) as exc:
            logger.warn(f'invalid SAMP {samp_name}: {exc}')
            return []


        if samp_rpc_id == SampRpc.DIALOG_RESPONSE:

            try:
                from core.bitstream import BitStream as _BSs2
                _tmp = _BSs2(rpc_payload)
                _tmp_id = _tmp.read_uint16()
                if _tmp_id == 1002 and getattr(self, '_last_spawn_select', None):
                    _tmp_resp = _tmp.read_uint8()
                    _tmp_item = _tmp.read_uint16()
                    if _tmp_resp == 0:
                        _spawns = self._last_spawn_select
                        _info = "\n".join([s["place_name"] for s in _spawns])
                        samp_payload_s = SampRpcBuilder.dialog_box_payload(1002, 2, "Выберите место спавна", "Выбрать", "", _info)
                        self._queue_samp_entry({'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.SCR_DIALOG_BOX, samp_payload_s)), 'reliability': SampRel.RELIABLE, 'ordering_channel': 0}, SampPriority.MEDIUM_PRIORITY)
                        return []
                    _spawns = self._last_spawn_select
                    if not (0 <= _tmp_item < len(_spawns)):
                        return []
                    _tval = int(_spawns[_tmp_item].get('t', _tmp_item))
                    import json as _js_sp
                    _jb_sp = _js_sp.dumps({'t': _tval}, separators=(',', ':')).encode('utf-8')
                    from core.bitstream import BitStream as _BSsp
                    _bssp = _BSsp()
                    _bssp.write_uint16(50)
                    _bssp.write_uint32(len(_jb_sp))
                    _bssp.write_bytes(_jb_sp)
                    from br_side.packets import BrBodyBuilder as _BBBsp
                    from br_side.constants import OutgoingPacketID as _BOutsp
                    _body_sp = _BBBsp.create(_BOutsp.USER_INTERFACE_SYNC, _bssp.get_bytes())
                    logger.info(f"SMP>BR spawn select item={_tmp_item} t={_tval}")
                    self._last_spawn_select = None
                    return [{"body": _body_sp, "reliability": br_reliability, "ordering_channel": br_channel}]
            except Exception as _es:
                logger.warn(f"spawn response failed {_es}")
            try:
                from core.bitstream import BitStream as _BS2
                _bs2 = _BS2(rpc_payload)
                _dlg_id = _bs2.read_uint16()
                if _dlg_id == self._quest_dialog_id:
                    self._quest_dialog_close_at = 0.0
                _resp = _bs2.read_uint8()
                _item = _bs2.read_uint16()
                if _item == 0xFFFF:
                    _item = -1
                _tlen = _bs2.read_uint8()
                _txt = _bs2.read_string(_tlen, 'cp1251', errors='ignore') if _tlen else ''
                if getattr(self, '_last_npc_dialog', None) and _dlg_id == 1001:
                    try:
                        _dlg = self._last_npc_dialog
                        _btns = _dlg.get('buttons', [])
                        if _dlg.get('single'):
                            _b0 = _btns[0] if _btns else None
                            _bk = int(_b0.get('bk', 0)) if isinstance(_b0, dict) else 0
                        else:
                            _idx = int(_item) - int(_dlg.get('offset', 0))
                            if not (isinstance(_btns, list) and 0 <= _idx < len(_btns)):
                                return []
                            _bx = _btns[_idx]
                            _bk = int(_bx.get('bk', 0)) if isinstance(_bx, dict) else 0
                        import json as _json_npc
                        _j_npc = {"bk": _bk}
                        _jb_npc = _json_npc.dumps(_j_npc, separators=(',', ':')).encode('utf-8')
                        from core.bitstream import BitStream as _BSn
                        _bsn = _BSn()
                        _bsn.write_uint16(63)
                        _bsn.write_uint32(len(_jb_npc))
                        _bsn.write_bytes(_jb_npc)
                        from br_side.packets import BrBodyBuilder as _BBB_n
                        from br_side.constants import OutgoingPacketID as _BOut_n
                        _body_n = _BBB_n.create(_BOut_n.USER_INTERFACE_SYNC, _bsn.get_bytes())
                        logger.info(f"SMP>BR NPC dialog response item={_item} bk={_bk}")
                        self._last_npc_dialog = None
                        return [{"body": _body_n, "reliability": br_reliability, "ordering_channel": br_channel}]
                    except Exception as _en:
                        logger.warn(f"npc response failed {_en}")
                import json as _json2


                _dlg_style = None
                try:
                    _styles = getattr(self, '_br_dialog_styles', None)
                    if isinstance(_styles, dict) and int(_dlg_id) in _styles:
                        _dlg_style = int(_styles[int(_dlg_id)])
                    else:
                        _last = getattr(self, '_last_br_dialog', None)
                        if isinstance(_last, dict) and 'style' in _last:
                            _dlg_style = int(_last['style'])
                except (TypeError, ValueError):
                    _dlg_style = None


                _j = {"r": int(_resp), "i": str(_txt), "l": int(_item)}
                _jbytes = _json2.dumps(_j, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                from br_side.packets import BrBodyBuilder as _BBB2
                from br_side.constants import OutgoingPacketID as _BOut2
                _inner = _jbytes

                from core.bitstream import BitStream as _BS3
                _bs3 = _BS3()
                _bs3.write_uint16(10)
                _bs3.write_uint32(len(_jbytes))
                _bs3.write_bytes(_jbytes)
                _body2 = _BBB2.create(_BOut2.USER_INTERFACE_SYNC, _bs3.get_bytes())
                logger.info(f"SMP>BR dialog response id={_dlg_id} style={_dlg_style} button={_resp} item={_item}")
                return [{"body": _body2, "reliability": br_reliability, "ordering_channel": br_channel}]
            except Exception as exc2:
                logger.warn(f"dialog response convert failed {exc2} payload={rpc_payload[:32].hex()}")
        if samp_rpc_id == SampRpc.CLIENT_JOIN:
            joined = samp_parsers.parse_client_join(rpc_payload)
            incoming_nick = joined["nickname"] if joined else "Player"
            if self._session_nickname is None:
                self._session_nickname = incoming_nick
            nickname = self._session_nickname
            if incoming_nick != nickname:
                logger.info(f"[AUTH] RakSAMP changed nick to {incoming_nick!r}; keeping {nickname!r}")

            br_payload, _bitlen = BrRpcBuilder.client_join_payload(nickname)

            logger.info(
                f"RPC CLIENT_JOIN nick='{nickname}' -> BR CLIENT_JOIN "
                f"(id {BrRpc.CLIENT_JOIN})"
            )

            return [{
                "body": BrRpcBuilder.rpc_body(
                    BrRpcBuilder.create(BrRpc.CLIENT_JOIN, br_payload)
                ),
                "reliability": BrRel.RELIABLE_ORDERED,
                "ordering_channel": 0,
            }]

        br_rpc_id = RPC_ID_SAMP_TO_BR.get(samp_rpc_id)

        if br_rpc_id is None:
            logger.packet(
                "SMP>BR",
                f"rpc {samp_name}({samp_rpc_id}): no mapping, dropped",
            )
            return []

        if (os.environ.get("RAWT_QUEST_PROBE") == "1"
                and samp_rpc_id == SampRpc.SERVER_COMMAND
                and rpc_payload[4:] in (b"/quest", b"/gps")):
            logger.info(f"[QUEST] command translated {rpc_payload[4:].decode('ascii')} -> BR RPC {br_rpc_id}")

        logger.packet(
            "SMP>BR",
            f"rpc {samp_name} -> br id {br_rpc_id} "
            f"({len(rpc_payload)}B payload passed through)",
        )

        br_reliability = (BrRel.RELIABLE_ORDERED if samp_rpc_id == SampRpc.SPAWN else
                          BrRel.RELIABLE_SEQUENCED if samp_rpc_id in (SampRpc.ENTER_VEHICLE, SampRpc.EXIT_VEHICLE)
                          else BrRel.RELIABLE)
        br_channel = 0
        return [{
            "body": BrRpcBuilder.rpc_body(
                BrRpcBuilder.create(br_rpc_id, rpc_payload, payload_bitlen)
            ),
            "reliability": br_reliability,
            "ordering_channel": br_channel,
        }]

    @staticmethod
    def _samp_rpc_name(rpc_id: int) -> str:
        for name, value in vars(SampRpc).items():
            if name.isupper() and value == rpc_id:
                return name
        return f"rpc_{rpc_id}"

    @staticmethod
    def _br_rpc_name(rpc_id: int) -> str:
        for name, value in vars(BrRpc).items():
            if name.isupper() and value == rpc_id:
                return name
        return f"rpc_{rpc_id}"

    def _send_entries_to_br(self, entries: list[dict]) -> bool:
        if self._br_sock is None:
            return False

        for entry in entries:
            start_number = self._br_builder.message_number
            datagrams = self._br_builder.build_datagrams([entry])
            reliable = entry.get('reliability', BrRel.RELIABLE) in (
                BrRel.RELIABLE, BrRel.RELIABLE_ORDERED, BrRel.RELIABLE_SEQUENCED)
            for offset, datagram in enumerate(datagrams):
                number = (start_number + offset) & 0xffff
                shop_click = ({b'\x0b\xb5\xf0\x80\x28\x18': 'вправо 773',
                               b'\x0b\xb5\xf0\x87\xe0\x10': 'Купить 764'}
                              .get(entry['body']))
                if reliable:
                    if number in self._br_resends:
                        raise RuntimeError('BR reliable message number still unacknowledged; reconnect required')
                    self._br_resends[number] = {
                        'data': datagram, 'next': time.monotonic() + BR_RESEND_INTERVAL,
                        'sent': time.monotonic(), 'retries': 0,
                        'trace_ui10': entry['body'].startswith(b'\x1b\x0a\x00'),
                        'trace_shop_click': shop_click,
                        'trace_helper': entry.get('trace_helper', False),
                    }
                    if self._br_resends[number]['trace_ui10']:
                        logger.info(f'BR UI10 transport sent msg={number} reliability={entry["reliability"]} channel={entry.get("ordering_channel", 0)}')
                    if self._br_resends[number]['trace_helper']:
                        logger.info(f'[QUEST] помощник: RPC 413 передан в транспорт, msg={number}')
                try:
                    self._send_to_br(datagram)
                    if shop_click:
                        logger.info(f'[QUEST] отправлена кнопка {shop_click}, msg={number}')
                except OSError as exc:
                    if not reliable:
                        raise
                    logger.warn(f'BR reliable send retained for retry: {exc}')
        return True

    def _process_br_resends(self) -> None:
        if self._br_sock is None:
            return
        now = time.monotonic()
        for number, item in list(self._br_resends.items()):
            if now < item['next']:
                continue
            try:
                self._send_to_br(item['data'])
            except OSError as exc:
                logger.warn(f'BR resend failed msg={number}: {exc}')
            item['retries'] += 1
            item['next'] = now + BR_RESEND_INTERVAL
            if item['retries'] in (1, 5, 15):
                logger.warn(f'BR waiting for transport ACK msg={number}, retries={item["retries"]}')

    def _handle_br_ack(self, ranges) -> None:
        now = time.monotonic()
        for number in list(self._br_resends):
            if any(first <= number <= last for first, last in ranges):
                item = self._br_resends.pop(number)
                if item.get('trace_ui10'):
                    logger.info(f'BR UI10 transport ACK msg={number} retries={item["retries"]}')
                if item.get('trace_shop_click'):
                    logger.info(f'[QUEST] сервер подтвердил доставку кнопки {item["trace_shop_click"]}, msg={number}')
                if item.get('trace_helper'):
                    logger.info(f'[QUEST] помощник: доставка RPC 413 подтверждена, msg={number}, retries={item["retries"]}')
                if not item['retries']:
                    self._update_ping_from_rtt('br', (now - item['sent']) * 1000)


    def _handle_br_datagram(self, data: bytes) -> None:
        self._br_last_rx = time.monotonic()
        if self._br_silent:
            self._br_silent = False
            logger.info('[NET] BR recovered: server packets resumed')

        if data[:4] == b'SAMP':
            logger.packet("BR>SMP", f"SAMP-magic passthrough ({len(data)}B raw)")
            self._send_to_samp(data)
            return
        events = br_parsers.parse_datagram(
            data,
            split_store=self._br_splits,
            receive_state=self._br_receive,
        )

        for event in events:
            if event.get("kind") in ("packet", "fragment", "duplicate") and event.get("reliability") in (
                BrRel.RELIABLE,
                BrRel.RELIABLE_ORDERED,
                BrRel.RELIABLE_SEQUENCED,
            ):
                self._queue_br_ack(event["message_number"])

        for event in events:
            kind = event.get("kind")

            if kind == "ack":
                self._handle_br_ack(event['ranges'])
            elif kind == "offline":
                self._br_offline_to_samp(event)

            elif kind == "fragment":
                pass

            elif kind == "packet":
                trace_hint = event.get("body", b"").startswith(b"\x1b\x57\x00")
                delivered_packets = self._br_receive.deliver(event)
                if trace_hint:
                    logger.info(f"BR UI87 received msg={event['message_number']} reliability={event['reliability']} "
                                f"channel={event.get('ordering_channel')} index={event.get('ordering_index')} "
                                f"delivered={bool(delivered_packets)}")
                for delivered in delivered_packets:
                    if self._emit("OnPacketBRReceive", delivered):
                        continue
                    translated = self._translate_br_packet(delivered)
                    self._process_br_deferred()
                    if translated and not self._emit("OnSendPacketSAMP", translated):
                        for entry in translated:
                            self._queue_samp_entry(entry, SampPriority.HIGH_PRIORITY)

            elif kind == "raw":
                logger.debug(
                    f"BR>SMP raw {len(data)}B dropped: {data[:16].hex()}"
                )

    def _br_offline_to_samp(self, event: dict) -> None:
        packet_id = event["packet_id"]

        if packet_id == BrInID.OPEN_CONNECTION_REPLY:
            logger.info("OPEN_CONNECTION_REPLY <- BR, -> samp client")

            self._send_to_samp(bytes([SampID.OPEN_CONNECTION_REPLY]))
            return

        logger.debug(f"br offline id={packet_id} ignored")

    def _translate_br_packet(self, event: dict) -> list[dict]:
        body = event["body"]

        if not body:
            return []

        packet_id = body[0]
        payload = body[1:]
        name = br_parsers.PACKET_BODY_NAMES.get(packet_id, f"id_{packet_id}")

        if packet_id in (BrInID.DISCONNECTION_NOTIFICATION, BrInID.CONNECTION_LOST,
                          BrInID.CONNECTION_ATTEMPT_FAILED, BrInID.CONNECTION_BANNED,
                          BrInID.INVALID_PASSWORD):
            self._br_resends.clear()
            self._br_auth_queue.clear()
            self._br_deferred_queue.clear()
            self._auth_pending_sent = False
            self._auth_wait_since = None
            logger.warn(f'[BR] Connection ended/rejected: packet_id={packet_id}; auth sends cancelled')

        samp_reliability = REL_BR_TO_SAMP.get(
            event["reliability"],
            SampRel.RELIABLE,
        )
        samp_channel = (event.get("ordering_channel") or 0) & 0x1F


        if packet_id == BrInID.USER_INTERFACE_SYNC:

            try:
                from core.bitstream import BitStream as _BS
                import json as _json
                _bs = _BS(payload)
                if _bs.remaining_bits >= 48:
                    _gid = _bs.read_uint16()
                    _jlen = _bs.read_uint32()
                    if _jlen <= _bs.remaining_bits // 8:
                        _jbytes = _bs.read_bytes(_jlen)
                        try:
                            _j = _json.loads(_jbytes.decode('utf-8', errors='ignore'))
                            if isinstance(_j, dict) and _gid == 10 and 'c' in _j:
                                try:
                                    style = int(_j.get('i', 0))
                                except (TypeError, ValueError):
                                    style = 0
                                title = str(_j.get('c', ''))
                                info = str(_j.get('s', ''))
                                self._check_blocked_dialog(title)
                                btn1 = str(_j.get('l', ''))
                                btn2 = str(_j.get('r', ''))
                                dlg_id = 0
                                self._last_br_dialog = {'id': dlg_id, 'style': style}
                                try:
                                    self._br_dialog_styles[dlg_id] = style
                                except (TypeError, ValueError):
                                    pass
                                try:
                                    samp_payload = SampRpcBuilder.dialog_box_payload(dlg_id, style, title, btn1, btn2, info)
                                except Exception as _be:
                                    logger.warn(f"DIALOG build failed style={style} title={title[:30]!r} info_len={len(info)}: {_be}")
                                    return []
                                logger.info(f"BR dialog open gui=10 id={dlg_id} style={style} title={title[:40]!r}")
                                if os.environ.get("RAWT_QUEST_PROBE") == "1" and self._auth_state['auth_completed']:
                                    self._quest_dialog_id = dlg_id
                                    self._quest_dialog_close_at = time.monotonic() + 1.0
                                    self._pick_quest_menu(title, info)
                                    self._create_quest_bank_account(title, info)
                                    self._transfer_dialog(title, info)
                                    self._confirm_quest_shop(title, info)
                                    self._post_dialog(title, info)
                                if os.environ.get("RAWT_QUEST_PROBE") == "1" and any(
                                        word in (title + info).lower() for word in ("квест", "gps", "ближайш", "навигац", "банк")):
                                    logger.info(f"[QUEST] menu title={title[:80]!r} items={info[:1800]!r}")
                                if self._hide_quest_menu(title):
                                    return []
                                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.SCR_DIALOG_BOX, samp_payload)), "reliability": samp_reliability, "ordering_channel": samp_channel}]
                            elif isinstance(_j, dict) and _gid == 10:
                                logger.warn(f"DIALOG gui=10 unexpected shape keys={sorted(_j.keys())} raw={_jbytes[:160]!r}")
                        except Exception as _e:
                            logger.warn(f"DIALOG gui=10 parse failed: {_e}")
            except Exception:
                pass

            try:
                from core.bitstream import BitStream as _BSi
                import json as _jsi
                _bsi = _BSi(payload)
                if _bsi.remaining_bits >= 48:
                    _gid2 = _bsi.read_uint16()
                    _jlen2 = _bsi.read_uint32()
                    if _jlen2 <= _bsi.remaining_bits // 8:
                        _jb2 = _bsi.read_bytes(_jlen2)
                        try:
                            _jd = _jsi.loads(_jb2.decode('utf-8', errors='ignore'))
                            if isinstance(_jd, dict):
                                if _gid2 == 100 and _jd.get("o") == 1 and type(_jd.get("id")) is int and _jd["id"] > 0:
                                    logger.info(f"[ACCOUNT] permanent_id={_jd['id']}")
                                if _gid2 == 127 and isinstance(_jd.get("rub"), int):
                                    self._post_balance = _jd["rub"]
                                    logger.info(f"[QUEST] наличные: {_jd['rub']} руб. (ответ сервера)")
                                if _gid2 == 74 and _jd.get("o") == 1 and isinstance(_jd.get("pr"), list):
                                    logger.info(f"[POST] все награды UI74 fl={_jd.get('fl')}: "
                                                f"{[(i.get('id'), i.get('n'), i.get('st'), i.get('td')) for i in _jd['pr'] if isinstance(i, dict)]}")
                                if os.environ.get("RAWT_QUEST_AUTO") == "1":
                                    self._post_ui(_gid2, _jd)
                                    if (_gid2 == 13 and self._quest_shop_kind and
                                            any(text in str(_jd.get("i", "")) for text in
                                                ("покупкой новой одежды", "Новый аксессуар добавлен"))):
                                        self._quest_shop_confirmed = True
                                        logger.info(f"[QUEST] магазин {self._quest_shop_kind}: покупка подтверждена сервером")
                                    if self._quest_shop_kind and _gid2 in (112, 181):
                                        if _jd.get("o") == 0 or _jd.get("c") == 1:
                                            self._quest_shop_ui = 0
                                        else:
                                            self._quest_shop_ui = _gid2
                                            if (_gid2 == 181 and self._quest_shop_open_requested
                                                    and self._auth_state['auth_completed']):
                                                foot = getattr(self, "_last_onfoot_sync", None)
                                                if foot and time.monotonic() - foot[0] <= 3.0 and foot[3] > 1000:
                                                    self._buy_quest_shop_ui()
                                if (os.environ.get("RAWT_QUEST_PROBE") == "1"
                                        and time.monotonic() < self._quest_nav_trace_until):
                                    logger.info(f"[QUEST] nav ui={_gid2} data={str(_jd)[:1000]}")
                                if os.environ.get("RAWT_QUEST_PROBE") == "1":
                                    if _gid2 == 39 and _jd.get("o") == 1:
                                        logger.info(f"[QUEST] goal={_jd.get('mq', '')!r} state={str(_jd)[:500]}")
                                        if os.environ.get("RAWT_QUEST_AUTO") == "1":
                                            goal = str(_jd.get("mq", "")).lower()
                                            if "магазин одежды" in goal or goal == "купить одежду":
                                                kind = "одежды"
                                            elif "магазине аксессуаров" in goal:
                                                kind = "аксессуаров"
                                            else:
                                                kind = self._quest_shop_kind
                                            if kind != self._quest_shop_kind:
                                                self._quest_shop_kind = kind
                                                self._quest_shop_confirmed = False
                                                self._quest_shop_selection_started = False
                                                self._quest_shop_ui = 0
                                                self._quest_shop_open_requested = False
                                        if (os.environ.get("RAWT_BANK_AUTO") == "1" or
                                                os.environ.get("RAWT_QUEST_AUTO") == "1") and _jd.get("mq") == "Вернуться к Помощнику":
                                            self._quest_reward_pending = True
                                            self._quest_helper_marker = None
                                        if (os.environ.get("RAWT_BANK_AUTO") == "1"
                                                and str(_jd.get("mq", "")).strip().lower() == "открыть счёт в банке"):
                                            self._quest_bank_state = "menu"
                                            self._quest_bank_accept = None
                                    elif _gid2 == 31 and _jd.get("h") == "Задание выполнено":
                                        logger.info(f"[QUEST] reward={str(_jd)[:500]}")
                                        self._quest_reward_pending = False
                                        self._quest_bank_accept = None
                                        self._quest_shop_kind = None
                                if _gid2 == 76 and _jd.get('o') == 1:
                                    name = str(_jd.get('ur', 'unknown'))
                                    if os.environ.get("RAWT_QUEST_PROBE") == "1":
                                        if self._auth_state['auth_completed']:
                                            self._queue_quest_cinematic_skip(name)
                                        else:
                                            self._quest_cinematic_pending = name
                                            logger.info(f"[QUEST] cinematic waiting for authentication: {name}")
                                        return []
                                    msg = f"Запустилась катсцена {name} введите /skip чтобы скипнуть ее"
                                    samp_payload = SampRpcBuilder.client_message_payload(0xFF0000FF, msg)
                                    self._queue_samp_entry({'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.CLIENT_MESSAGE, samp_payload)), 'reliability': SampRel.RELIABLE, 'ordering_channel': 0}, SampPriority.MEDIUM_PRIORITY)

                                    self._last_cinematic = name
                                    logger.info(f"Cinematic started {name}")
                                    return []

                                if _gid2 == 65 and _jd.get('o') == 1:
                                    hdr = str(_jd.get('h','')); txt = str(_jd.get('s','')); btn = str(_jd.get('b',''))
                                    try:
                                        _ct = int(_jd.get('t', 2))
                                    except:
                                        _ct = 2
                                    self._last_call = {'t': _ct}
                                    msg = f"[CALL] {hdr}: {txt} [{btn}] — принять: /y"
                                    samp_payload = SampRpcBuilder.client_message_payload(0xFFAA00FF, msg)
                                    self._queue_samp_entry({'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.CLIENT_MESSAGE, samp_payload)), 'reliability': SampRel.RELIABLE, 'ordering_channel': 0}, SampPriority.MEDIUM_PRIORITY)
                                    return []

                                if _gid2 == 13 and _jd.get('o') == 1:
                                    txt = str(_jd.get('i',''))
                                    self._quest_wait_notice(txt)
                                    msg = f"[NOTIFICATION] {txt}"
                                    samp_payload = SampRpcBuilder.client_message_payload(0xFFFF00FF, msg)
                                    self._queue_samp_entry({'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.CLIENT_MESSAGE, samp_payload)), 'reliability': SampRel.RELIABLE, 'ordering_channel': 0}, SampPriority.MEDIUM_PRIORITY)
                                    return []

                                if _gid2 == 39 and _jd.get('o') == 1:
                                    qtext = str(_jd.get('mq',''))
                                    msg = f"[QUEST] {qtext}"
                                    samp_payload = SampRpcBuilder.client_message_payload(0x00FF00FF, msg)
                                    self._queue_samp_entry({'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.CLIENT_MESSAGE, samp_payload)), 'reliability': SampRel.RELIABLE, 'ordering_channel': 0}, SampPriority.MEDIUM_PRIORITY)
                                    return []

                                if _gid2 == 63 and (_jd.get('o') == 1 or
                                                       (self._quest_bank_accept and _jd.get('t') == 1)):
                                    pending = self._quest_bank_accept
                                    buttons = _jd.get('b', [])
                                    if (pending and time.monotonic() <= pending[1]
                                            and "помощник" in str(_jd.get('n', '')).lower()
                                            and isinstance(buttons, list)
                                            and any(isinstance(btn, dict) and btn.get('bk') == 0 for btn in buttons)):
                                        response = BrBodyBuilder.create(BrOutID.USER_INTERFACE_SYNC,
                                            InterfaceSyncPayloadBuilder.create(63, {"bk": 0}))
                                        self._schedule_br_deferred([{"body": response,
                                            "reliability": BrRel.RELIABLE, "ordering_channel": 0}], delay=1.5)
                                        self._quest_bank_accept = (pending[0] - 1, pending[1]) if pending[0] > 1 else None
                                        logger.info(f"[QUEST] задание: подтверждение помощника {3 - pending[0]}/2")
                                        return []
                                    nname = str(_jd.get('n','NPC'))
                                    ntext = str(_jd.get('d',''))
                                    raw_btns = _jd.get('b', [])
                                    _rbtns = [b for b in raw_btns if isinstance(b, dict)] if isinstance(raw_btns, list) else []
                                    btns = [str(b.get('bn','')) for b in _rbtns]
                                    if len(btns) <= 1:

                                        _btn = btns[0] if btns else "OK"
                                        self._last_npc_dialog = {'buttons': _rbtns, 'single': True}
                                        samp_payload2 = SampRpcBuilder.dialog_box_payload(1001, 0, nname, _btn, "Закрыть", ntext)
                                        self._queue_samp_entry({'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.SCR_DIALOG_BOX, samp_payload2)), 'reliability': SampRel.RELIABLE, 'ordering_channel': 0}, SampPriority.MEDIUM_PRIORITY)
                                        logger.info(f"NPC dialog {nname} -> SAMP (single)")
                                        return []
                                    _rows = ntext.split('\n') if ntext else []
                                    _rows_off = len(_rows)
                                    _rows.extend([f"{i+1}. {b}" for i, b in enumerate(btns)])
                                    info = "\n".join(_rows)
                                    btn1 = btns[0]
                                    btn2 = btns[1]

                                    self._last_npc_dialog = {'buttons': _rbtns, 'offset': _rows_off}
                                    samp_payload2 = SampRpcBuilder.dialog_box_payload(1001, 2, nname, btn1, btn2, info)
                                    self._queue_samp_entry({'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.SCR_DIALOG_BOX, samp_payload2)), 'reliability': SampRel.RELIABLE, 'ordering_channel': 0}, SampPriority.MEDIUM_PRIORITY)
                                    logger.info(f"NPC dialog {nname} -> SAMP")
                                    return []


                                if _gid2 == 50:
                                    if not (isinstance(_jd, dict) and isinstance(_jd.get('m'), list) and len(_jd['m']) > 0):
                                        return []
                                    try:
                                        _known_spawns = {0: (2, "Фракция"), 1: (0, "Вокзал"), 2: (1, "Последнее место"), 3: (3, "Гараж"), 4: (4, "Дом"), 5: (6, "Семейный гараж"), 6: (7, "Семейный дом"), 7: (5, "Яхта")}
                                        _spawns = []
                                        for _s in _jd['m']:
                                            if isinstance(_s, dict):
                                                try:
                                                    _sid = int(_s.get('id', _s.get('place', 0)))
                                                except:
                                                    continue
                                                _kp = _known_spawns.get(_sid)
                                                _pname = str(_s.get('place_name', _s.get('name', ''))) or (_kp[1] if _kp else f"Спавн {_sid}")
                                                _spawns.append({"id": _sid, "place_name": _pname, "t": _sid})
                                            else:
                                                try:
                                                    _sid = int(_s)
                                                except:
                                                    continue
                                                _kp = _known_spawns.get(_sid, (None, None))
                                                _pname = _kp[1] if _kp[1] else f"Спавн {_sid}"
                                                _spawns.append({"id": _sid, "place_name": _pname, "t": _sid})
                                        if not _spawns:
                                            return []
                                        _info = "\n".join([s["place_name"] for s in _spawns])
                                        self._last_spawn_select = _spawns
                                        samp_payload_s = SampRpcBuilder.dialog_box_payload(1002, 2, "Выберите место спавна", "Выбрать", "", _info)
                                        self._queue_samp_entry({'body': SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.SCR_DIALOG_BOX, samp_payload_s)), 'reliability': SampRel.RELIABLE, 'ordering_channel': 0}, SampPriority.MEDIUM_PRIORITY)
                                        logger.info(f"Spawn select -> SAMP dialog 1002 with {len(_spawns)} spawns")
                                        return []
                                    except Exception as _se:
                                        logger.warn(f"spawn select failed {_se}")
                        except Exception as _e2:
                            pass
            except Exception:
                pass
            parsed = br_parsers.parse_interface_sync(payload)
            if parsed is not None:
                if parsed.get("state") in ("auth_allowed","registration_allowed","ack_auth","registration_continue_required",):
                    self._auth_handle_interface_sync(parsed)
                    return []
                logger.debug(f"BR interface_sync ignored: {parsed}")
            return []

        if packet_id == BrInID.AUTH_KEY:
            parsed = br_parsers.parse_auth_key(payload)

            if parsed is None:
                logger.warn(
                    f"bad BR AUTH_KEY body: {len(payload)}B "
                    f"{payload[:16].hex()}"
                )
                return []


            self._br_server_auth_key = parsed["key"]


            logger.info(
                f"AUTH_KEY <- BR len={parsed['key_len']} "
                f"key={parsed['key'][:16]}... | "
                f"-> client fixed key {FIXED_SAMP_AUTH_KEY}"
            )

            return [{
                "body": SampBodyBuilder.auth_key_body(FIXED_SAMP_AUTH_KEY),
                "reliability": SampRel.RELIABLE,
                "ordering_channel": 0,
            }]

        if packet_id == BrInID.CONNECTION_REQUEST_ACCEPTED:
            return self._synth_samp_accepted(samp_reliability)

        if packet_id == BrInID.RPC:
            return self._translate_br_rpc(payload, samp_reliability, samp_channel)


        if packet_id == 0x1E:
            try:
                from core.bitstream import BitStream as _BSy
                _bs = _BSy(payload)
                _o = _BSy()
                _o.write_uint16(_bs.read_uint16())
                for _i in range(2):
                    _hb = _bs.read_bool()
                    _o.write_bool(_hb)
                    if _hb:
                        _o.write_uint16(_bs.read_uint16())
                _o.write_uint16(_bs.read_uint16())
                for _i in range(3):
                    _o.write_float(_bs.read_float())
                for _i in range(4):
                    _o.write_bool(_bs.read_bool())
                for _i in range(3):
                    _o.write_uint16(_bs.read_uint16())
                _hh = float(_bs.read_uint16())
                _aa = float(_bs.read_uint16())
                _o.write_bits(0xF if _hh >= 100.0 else (0 if _hh <= 0.0 else min(14, max(1, int(_hh / 7.0)))), 4)
                _o.write_bits(0xF if _aa >= 100.0 else (0 if _aa <= 0.0 else min(14, max(1, int(_aa / 7.0)))), 4)
                _o.write_uint8(_bs.read_uint8())
                _o.write_uint8(_bs.read_uint8())
                _vm = _bs.read_float()
                _o.write_float(_vm)
                if _vm != 0.0:
                    for _i in range(3):
                        _o.write_uint16(_bs.read_uint16())
                _hs = _bs.read_bool()
                _o.write_bool(_hs)
                if _hs:
                    _o.write_uint16(_bs.read_uint16())
                    for _i in range(3):
                        _o.write_float(_bs.read_float())
                _ha = _bs.read_bool()
                _o.write_bool(_ha)
                if _ha:
                    _o.write_bits(_bs.read_bits(32), 32)
                return [{"body": bytes([SampID.PLAYER_SYNC]) + _o.get_bytes(), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR player sync convert failed: {_e}")
        if packet_id == 0x22:
            try:
                from core.bitstream import BitStream as _BSv
                _bs = _BSv(payload)
                _o = _BSv()
                _o.write_uint16(_bs.read_uint16())
                for _i in range(4):
                    _o.write_uint16(_bs.read_uint16())
                for _i in range(4):
                    _o.write_bool(_bs.read_bool())
                for _i in range(3):
                    _o.write_uint16(_bs.read_uint16())
                for _i in range(3):
                    _o.write_float(_bs.read_float())
                _vm = _bs.read_float()
                _o.write_float(_vm)
                if _vm != 0.0:
                    for _i in range(3):
                        _o.write_uint16(_bs.read_uint16())
                _o.write_uint16(_bs.read_uint16())
                _vh = float(_bs.read_uint16())
                _va = float(_bs.read_uint16())
                _o.write_bits(0xF if _vh >= 100.0 else (0 if _vh <= 0.0 else min(14, max(1, int(_vh / 7.0)))), 4)
                _o.write_bits(0xF if _va >= 100.0 else (0 if _va <= 0.0 else min(14, max(1, int(_va / 7.0)))), 4)
                _o.write_uint8(_bs.read_uint8())
                _o.write_bool(_bs.read_bool())
                _o.write_bool(_bs.read_bool())
                _o.write_bool(False)
                _o.write_bool(False)
                _o.write_bool(False)
                return [{"body": bytes([SampID.VEHICLE_SYNC]) + _o.get_bytes(), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR vehicle sync convert failed: {_e}")

        if packet_id == 33:
            try:
                from core.bitstream import BitStream as _BSp
                _bs = _BSp(payload)
                _o = _BSp()
                _o.write_uint16(_bs.read_uint16())
                _o.write_uint16(_bs.read_uint16())
                _o.write_bits(_bs.read_bits(2), 2)
                _o.write_bits(_bs.read_bits(6), 6)
                _o.write_bits(_bs.read_bits(2), 2)
                _o.write_bits(_bs.read_bits(6), 6)
                _o.write_uint8(min(255, _bs.read_uint16()))
                _o.write_uint8(min(255, _bs.read_uint16()))
                _o.write_uint16(_bs.read_uint16())
                _o.write_uint16(_bs.read_uint16())
                _o.write_uint16(_bs.read_uint16())
                _o.write_float(_bs.read_float())
                _o.write_float(_bs.read_float())
                _o.write_float(_bs.read_float())
                return [{"body": bytes([SampID.PASSENGER_SYNC]) + _o.get_bytes(), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR passenger sync convert failed: {_e}")

        if packet_id in (0x1E, 0x22, 0x26, 0x0C):
            samp_packet_id = PACKET_ID_BR_TO_SAMP.get(packet_id)
            if samp_packet_id is None:

                samp_packet_id = packet_id


            return [{"body": bytes([samp_packet_id]) + payload, "reliability": samp_reliability, "ordering_channel": samp_channel}]
        samp_packet_id = PACKET_ID_BR_TO_SAMP.get(packet_id)

        if samp_packet_id is None:
            logger.packet(
                "BR>SMP",
                f"{name}: no SAMP mapping, dropped",
            )
            return []

        logger.packet(
            "BR>SMP",
            f"{name} ({len(payload)}B payload)",
        )

        return [{
            "body": bytes([samp_packet_id]) + payload,
            "reliability": samp_reliability,
            "ordering_channel": samp_channel,
        }]

    def _synth_samp_accepted(self, samp_reliability: int) -> list[dict]:


        client_ip = self._client_addr[0] if self._client_addr else "127.0.0.1"
        client_port = self._client_addr[1] if self._client_addr else 0

        binary_address = struct.unpack(
            "<I",
            socket.inet_aton(client_ip),
        )[0]
        server_challenge = struct.unpack("<I", os.urandom(4))[0]

        logger.info(
            "CONNECTION_REQUEST_ACCEPTED <- BR, -> samp "
            f"player_index=0 challenge={server_challenge:#x}"
        )

        return [{
            "body": SampBodyBuilder.connection_request_accepted(
                binary_address,
                client_port,
                0,
                server_challenge,
            ),
            "reliability": SampRel.RELIABLE,
            "ordering_channel": 0,
        }]

    def _translate_br_rpc(
        self,
        rpc_frame: bytes,
        samp_reliability: int,
        samp_channel: int,
    ) -> list[dict]:
        parsed = br_parsers.read_rpc(rpc_frame)

        if parsed is None:
            logger.warn("bad BR RPC frame")
            return []

        br_rpc_id = parsed["rpc_id"]
        rpc_payload = parsed["payload"]
        rpc_payload_bitlen = parsed["payload_bitlen"]
        br_name = self._br_rpc_name(br_rpc_id)
        if os.environ.get("RAWT_QUEST_PROBE") == "1" and time.monotonic() < self._quest_nav_trace_until:
            logger.info(f"[QUEST] nav rpc={br_rpc_id} payload={rpc_payload[:128].hex()}")

        if os.environ.get("RAWT_QUEST_PROBE") == "1" and br_rpc_id == BrRpc.SET_CHECKPOINT and len(rpc_payload) >= 16:
            x, y, z, radius = struct.unpack_from("<4f", rpc_payload)
            logger.info(f"[QUEST] checkpoint xyz=({x:.2f},{y:.2f},{z:.2f}) radius={radius:.2f}")

        if br_rpc_id == BrRpc.SCR_TOGGLE_PLAYER_CONTROLLABLE and not self.relay_toggle_controllable:
            logger.packet(
                "BR>SMP",
                f"rpc {br_name}({br_rpc_id}): dropped by config toggle_player_controllable=false",
            )
            return []

        if self.damage_ignore and br_rpc_id in (BrRpc.SCR_SET_PLAYER_HEALTH, BrRpc.SCR_SET_PLAYER_ARMOUR):
            try:
                _hp = struct.unpack_from('<f', rpc_payload, 0)[0] if len(rpc_payload) >= 4 else 100.0
            except Exception:
                _hp = 100.0
            if _hp < 100.0:
                logger.packet(
                    "BR>SMP",
                    f"rpc {br_name}({br_rpc_id}): dropped by config damage_ignore (value={_hp:.1f})",
                )
                return []


        if self._emit("OnRpcBRReceive", br_rpc_id, rpc_payload):
            return []
        if br_rpc_id == BrRpc.SCR_SET_INTERIOR and len(rpc_payload) == 1:
            interior = rpc_payload[0]
            if interior != self._interior_state:
                self._interior_state = interior
                self.api.send_br_rpc(BrRpc.INTERIOR_STATE, bytes([interior]))
                logger.info(f"BR interior state confirmed: {interior}; forwarding to SAMP client")
        if br_rpc_id == 450 and len(rpc_payload) == 4:
            position = int.from_bytes(rpc_payload, "little")
            if self._last_queue_position is None or position <= 10 or position <= self._last_queue_position - 25:
                logger.info(f"[QUEUE] server position {position}")
                self._last_queue_position = position
            return []
        if br_rpc_id == BrRpc.INIT_GAME:
            self._queue_init_game_response()

        if br_rpc_id == BrRpc.SERVER_JOIN:
            joined = br_parsers.parse_server_join(rpc_payload)
            if joined is None:
                logger.warn('invalid BR ServerJoin payload')
                return []
            return [{
                'body': SampRpcBuilder.rpc_body(SampRpcBuilder.server_join(**joined)),
                'reliability': samp_reliability,
                'ordering_channel': samp_channel,
            }]


        if br_rpc_id == BrRpc.CLIENT_MESSAGE:
            msg = br_parsers.parse_client_message(rpc_payload)

            if msg is None:
                logger.warn("bad BR CLIENT_MESSAGE payload")
                return []

            self._quest_wait_notice(msg["message"])

            if "Ваша машина была загружена." in msg["message"]:
                self._post_confirm_load()
            self._post_confirm_sale(msg["message"])

            samp_payload = SampRpcBuilder.client_message_payload(
                msg["color"],
                msg["message"],
            )

            logger.packet(
                "BR>SMP",
                f"rpc CLIENT_MESSAGE utf8->cp1251: {msg['message'][:40]!r}",
            )

            return [{
                "body": SampRpcBuilder.rpc_body(
                    SampRpcBuilder.create(
                        SampRpc.CLIENT_MESSAGE,
                        samp_payload,
                    )
                ),
                "reliability": samp_reliability,
                "ordering_channel": samp_channel,
            }]


        if br_rpc_id == BrRpc.SCR_DIALOG_BOX:
            dlg = br_parsers.parse_show_dialog(rpc_payload)

            if dlg is None:
                logger.warn("bad BR SCR_DIALOG_BOX payload")
                return []

            samp_payload = SampRpcBuilder.dialog_box_payload(
                dlg["dialog_id"],
                dlg["dialog_style"],
                dlg["dialog_title"],
                dlg["dialog_button1"],
                dlg["dialog_button2"],
                dlg["dialog_info"],
            )
            try:
                self._br_dialog_styles[int(dlg["dialog_id"])] = int(dlg["dialog_style"])
                self._last_br_dialog = {'id': int(dlg["dialog_id"]), 'style': int(dlg["dialog_style"])}
            except (TypeError, ValueError, KeyError):
                pass

            logger.info(
                f"BR dialog open rpc id={dlg['dialog_id']} "
                f"style={dlg['dialog_style']} title={dlg['dialog_title'][:40]!r}"
            )
            self._check_blocked_dialog(dlg["dialog_title"])
            if os.environ.get("RAWT_QUEST_PROBE") == "1" and self._auth_state['auth_completed']:
                self._quest_dialog_id = int(dlg['dialog_id'])
                self._quest_dialog_close_at = time.monotonic() + 1.0
                self._pick_quest_menu(dlg['dialog_title'], dlg['dialog_info'])
                self._create_quest_bank_account(dlg['dialog_title'], dlg['dialog_info'])
                self._transfer_dialog(dlg['dialog_title'], dlg['dialog_info'])
                self._confirm_quest_shop(dlg['dialog_title'], dlg['dialog_info'])
                self._post_dialog(dlg['dialog_title'], dlg['dialog_info'])
            if os.environ.get("RAWT_QUEST_PROBE") == "1" and any(
                    word in (dlg['dialog_title'] + dlg['dialog_info']).lower()
                    for word in ("квест", "gps", "ближайш", "навигац", "банк")):
                logger.info(f"[QUEST] menu title={dlg['dialog_title'][:80]!r} items={dlg['dialog_info'][:1800]!r}")
            if "Anti-Cheat" in dlg["dialog_title"]:
                logger.info(f"BR Anti-Cheat reason: {dlg['dialog_info'][:500]!r}")

            if self._hide_quest_menu(dlg['dialog_title']):
                return []

            return [{
                "body": SampRpcBuilder.rpc_body(
                    SampRpcBuilder.create(
                        SampRpc.SCR_DIALOG_BOX,
                        samp_payload,
                    )
                ),
                "reliability": samp_reliability,
                "ordering_channel": samp_channel,
            }]

        if br_rpc_id == BrRpc.SCR_DISPLAY_GAME_TEXT and len(rpc_payload) >= 12:
            length = struct.unpack_from("<I", rpc_payload, 8)[0]
            if length == len(rpc_payload) - 12 and length < 400:
                try:
                    text = rpc_payload[12:].decode("utf-8").encode("cp1251")
                except (UnicodeError, ValueError):
                    pass
                else:
                    rpc_payload = rpc_payload[:8] + struct.pack("<I", len(text)) + text
                    rpc_payload_bitlen = len(rpc_payload) * 8


        if br_rpc_id == BrRpc.SCR_CREATE_3D_TEXT_LABEL:
            try:
                from core.bitstream import BitStream
                bs = BitStream(rpc_payload)
                label_id = bs.read_uint16()
                color = bs.read_uint32()
                x = bs.read_float(); y = bs.read_float(); z = bs.read_float()
                draw = bs.read_float()
                use_los = bs.read_uint8()
                player = bs.read_uint16(); vehicle = bs.read_uint16()
                if bs.remaining_bits >= 32:
                    try:
                        text_len = bs.read_uint32()
                        if text_len <= bs.remaining_bits // 8:
                            text_br = bs.read_string(text_len, 'utf-8', errors='ignore')
                        else:
                            raise ValueError('len overflow')
                    except:
                        bs2tmp = BitStream(rpc_payload)
                        bs2tmp.read_uint16(); bs2tmp.read_uint32(); bs2tmp.read_float(); bs2tmp.read_float(); bs2tmp.read_float(); bs2tmp.read_float(); bs2tmp.read_uint8(); bs2tmp.read_uint16(); bs2tmp.read_uint16()
                        text_br = bs2tmp.read_compressed_string(4096, encoding='utf-8')
                else:
                    text_br = ''
                bs2 = BitStream()
                bs2.write_uint16(label_id)
                bs2.write_uint32(color)
                bs2.write_float(x); bs2.write_float(y); bs2.write_float(z)
                bs2.write_float(draw)
                bs2.write_uint8(use_los)
                bs2.write_uint16(player); bs2.write_uint16(vehicle)
                bs2.write_compressed_string(text_br, 'cp1251')
                samp_payload = bs2.get_bytes()
                self._br_labels.add(label_id)
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.CREATE_3D_TEXT_LABEL, samp_payload)), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as exc:
                logger.warn(f"3D text convert failed {exc}, fallback")


        if br_rpc_id == BrRpc.SCR_GIVE_PLAYER_MONEY:
            if len(rpc_payload) == 4:

                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.GIVE_PLAYER_MONEY, rpc_payload, parsed["payload_bitlen"])), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            else:

                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.REMOVE_PLAYER_FROM_VEHICLE, rpc_payload, parsed["payload_bitlen"])), "reliability": samp_reliability, "ordering_channel": samp_channel}]

        if br_rpc_id == BrRpc.SCR_VEHICLE_PARAMS:
            if len(rpc_payload) >= 3:
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.SET_VEHICLE_PARAMS_EX, rpc_payload, parsed["payload_bitlen"])), "reliability": samp_reliability, "ordering_channel": samp_channel}]


        if br_rpc_id == BrRpc.SCR_APPLY_ANIMATION:
            if len(rpc_payload) <= 1:
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.CONNECTION_REJECTED, rpc_payload, parsed["payload_bitlen"])), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.APPLY_PLAYER_ANIMATION, rpc_payload, parsed["payload_bitlen"])), "reliability": samp_reliability, "ordering_channel": samp_channel}]


        if br_rpc_id == BrRpc.SCR_SET_MAP_ICON and len(rpc_payload) >= 20:
            try:
                from core.bitstream import BitStream as _BSm
                _bs = _BSm(rpc_payload)
                _mid = _bs.read_uint16()
                _mx = _bs.read_float()
                _my = _bs.read_float()
                _mz = _bs.read_float()
                _mtp = _bs.read_uint8()
                _mc = _bs.read_uint32()
                _ms = _bs.read_uint8()
                if os.environ.get("RAWT_QUEST_PROBE") == "1":
                    logger.info(f"[QUEST] map icon={_mid} xyz=({_mx:.2f},{_my:.2f},{_mz:.2f}) type={_mtp}")
                    self._record_bank_marker(_mx, _my, _mz, _mtp)
                    if self._quest_reward_pending and _mid == 0 and _mtp == 85:
                        self._quest_helper_marker = (_mx, _my, _mz)
                _o = _BSm()
                _o.write_uint8(_mid & 0xFF)
                _o.write_float(_mx)
                _o.write_float(_my)
                _o.write_float(_mz)
                _o.write_uint8(_mtp)
                _o.write_uint32(_mc)
                _o.write_uint8(_ms)
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.SET_MAP_ICON, _o.get_bytes())), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR set_map_icon convert failed: {_e}")


        if br_rpc_id == BrRpc.SCR_GIVE_PLAYER_WEAPON:
            if len(rpc_payload) != 8:
                logger.warn(f"BR give_weapon bad size: {len(rpc_payload)}B, dropped")
                return []
            return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.GIVE_PLAYER_WEAPON, rpc_payload, parsed["payload_bitlen"])), "reliability": samp_reliability, "ordering_channel": samp_channel}]


        if br_rpc_id == BrRpc.SCR_SHOW_TEXT_DRAW:
            try:
                if len(rpc_payload) < 67:
                    raise ValueError(f'truncated ShowTextDraw ({len(rpc_payload)}B)')
                _td_id = struct.unpack_from('<H', rpc_payload, 0)[0]
                self._br_textdraws.add(_td_id)
                _tlen = struct.unpack_from('<H', rpc_payload, 65)[0]
                if 65 + 2 + _tlen != len(rpc_payload):
                    raise ValueError(f'text len mismatch ({_tlen} vs {len(rpc_payload)}B)')
                _txt = rpc_payload[67:67 + _tlen].decode('utf-8', errors='ignore')
                _enc = _txt.encode('cp1251', errors='ignore')
                samp_payload = rpc_payload[:65] + struct.pack('<H', len(_enc)) + _enc
                logger.packet(
                    "BR>SMP",
                    f"rpc SHOW_TEXT_DRAW id={_td_id} utf8->cp1251 ({len(rpc_payload)}B->{len(samp_payload)}B)",
                )
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.SHOW_TEXT_DRAW, samp_payload)), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR show_text_draw convert failed id={_td_id if len(rpc_payload) >= 67 else '?'}: {_e}")
                return []

        if br_rpc_id == BrRpc.SCR_TEXT_DRAW_SET_STRING:
            try:
                if len(rpc_payload) < 4:
                    raise ValueError(f'truncated TextDrawSetString ({len(rpc_payload)}B)')
                _tlen = struct.unpack_from('<H', rpc_payload, 2)[0]
                if 2 + 2 + _tlen != len(rpc_payload):
                    raise ValueError(f'text len mismatch ({_tlen} vs {len(rpc_payload)}B)')
                _td_id = struct.unpack_from('<H', rpc_payload, 0)[0]
                _txt = rpc_payload[4:4 + _tlen].decode('utf-8', errors='ignore')
                _enc = _txt.encode('cp1251', errors='ignore')
                samp_payload = rpc_payload[:2] + struct.pack('<H', len(_enc)) + _enc
                self._br_textdraws.add(_td_id)
                logger.packet(
                    "BR>SMP",
                    f"rpc TEXT_DRAW_SET_STRING id={_td_id} utf8->cp1251 ({len(rpc_payload)}B->{len(samp_payload)}B)",
                )
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.TEXT_DRAW_SET_STRING, samp_payload)), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR text_draw_set_string convert failed: {_e}")
                return []

        if br_rpc_id == BrRpc.SCR_HIDE_TEXT_DRAW:
            try:
                if len(rpc_payload) != 2:
                    raise ValueError(f'expected 2 bytes, got {len(rpc_payload)}B')
                _item = struct.unpack_from('<H', rpc_payload, 0)[0]
                self._br_textdraws.discard(_item)
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.HIDE_TEXT_DRAW, rpc_payload, parsed["payload_bitlen"])), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR hide_text_draw convert failed: {_e}")
                return []

        if br_rpc_id == BrRpc.SCR_DELETE_3D_TEXT_LABEL:
            try:
                if len(rpc_payload) != 2:
                    raise ValueError(f'expected 2 bytes, got {len(rpc_payload)}B')
                _item = struct.unpack_from('<H', rpc_payload, 0)[0]
                self._br_labels.discard(_item)
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.DELETE_3D_TEXT_LABEL, rpc_payload, parsed["payload_bitlen"])), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR delete_3d_text_label convert failed: {_e}")
                return []


        if br_rpc_id == BrRpc.CHAT_BUBBLE:
            try:
                if len(rpc_payload) < 15:
                    raise ValueError(f'truncated ChatBubble ({len(rpc_payload)}B)')
                _tlen = rpc_payload[14]
                if 15 + _tlen != len(rpc_payload):
                    raise ValueError(f'text len mismatch ({_tlen} vs {len(rpc_payload)}B)')
                _txt = rpc_payload[15:15 + _tlen].decode('utf-8', errors='ignore')
                _enc = _txt.encode('cp1251', errors='ignore')[:255]
                samp_payload = rpc_payload[:14] + bytes([len(_enc)]) + _enc
                logger.packet(
                    "BR>SMP",
                    f"rpc CHAT_BUBBLE utf8->cp1251 ({len(rpc_payload)}B->{len(samp_payload)}B)",
                )
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.CHAT_BUBBLE, samp_payload)), "reliability": samp_reliability, "ordering_channel": samp_channel}]
            except Exception as _e:
                logger.warn(f"BR chat_bubble convert failed: {_e}, passthrough")


        if br_rpc_id == BrRpc.DISABLE_CHECKPOINT and parsed["payload_bitlen"] == 0:
            return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.DISABLE_CHECKPOINT, b"")), "reliability": samp_reliability, "ordering_channel": samp_channel}]

        if br_rpc_id == BrRpc.WORLD_PLAYER_ADD:
            try:
                from core.bitstream import BitStream as _BSa
                _bs = _BSa(rpc_payload)
                _pid = _bs.read_uint16()
                _skin = _bs.read_uint32()
                _x = _bs.read_float()
                _y = _bs.read_float()
                _z = _bs.read_float()
                _rot = _bs.read_float()
                _fs = _bs.read_uint8()
                _bs.read_float()
                _bs.read_float()
                _o = _BSa()
                _o.write_uint16(_pid)
                _o.write_uint8(0)
                _o.write_uint32(_skin)
                _o.write_float(_x)
                _o.write_float(_y)
                _o.write_float(_z)
                _o.write_float(_rot)
                _o.write_uint32(0xFFFFFFFF)
                _o.write_uint8(_fs)
                return [{"body": SampRpcBuilder.rpc_body(SampRpcBuilder.create(SampRpc.WORLD_PLAYER_ADD, _o.get_bytes())), "reliability": SampRel.RELIABLE_ORDERED, "ordering_channel": 0}]
            except Exception as _e:
                logger.warn(f"BR world_player_add convert failed: {_e}")
        if br_rpc_id == BrRpc.REQUEST_SPAWN:
            if parsed['payload_bitlen'] != 8 or rpc_payload[0] not in (0, 1, 2):
                logger.warn('invalid BR RequestSpawn response')
                return []
            rpc_payload = SampRpcBuilder.request_spawn_payload(rpc_payload[0])
        elif br_rpc_id == BrRpc.SET_SPAWN_INFO:
            if parsed['payload_bitlen'] != 46 * 8:
                logger.warn('invalid BR SetSpawnInfo')
                return []
            self._spawn_info = rpc_payload
            for _, _, pending in self._samp_send_queue:
                if pending.get('local_class_response'):
                    pending['body'] = SampRpcBuilder.rpc_body(SampRpcBuilder.create(
                        SampRpc.REQUEST_CLASS, b'\x01' + self._spawn_info))
        elif br_rpc_id == BrRpc.REQUEST_CLASS:

            logger.debug('BR RequestClass response ignored: SA-MP is answered locally')
            return []

        samp_rpc_id = RPC_ID_BR_TO_SAMP.get(br_rpc_id)

        if samp_rpc_id is None:
            from samp_side.constants import RPC as SampRpcCheck
            if any(getattr(SampRpcCheck, n)==br_rpc_id for n in dir(SampRpcCheck) if n.isupper()):
                samp_rpc_id = br_rpc_id
                logger.packet("BR>SMP", f"rpc {br_name}({br_rpc_id}): fallback same ID")
            else:
                logger.packet(
                    "BR>SMP",
                    f"rpc {br_name}({br_rpc_id}): no SAMP mapping, dropped ({len(rpc_payload)}B payload, hex={rpc_payload[:16].hex()})",
                )
                return []

        logger.packet(
            "BR>SMP",
            f"rpc {br_name} -> samp id {samp_rpc_id} "
            f"({len(rpc_payload)}B payload passed through)",
        )


        if samp_rpc_id in (SampRpc.WORLD_PLAYER_ADD, SampRpc.WORLD_PLAYER_REMOVE):
            samp_reliability = SampRel.RELIABLE_ORDERED
            samp_channel = 0

        return [{
            "body": SampRpcBuilder.rpc_body(
                SampRpcBuilder.create(samp_rpc_id, rpc_payload, rpc_payload_bitlen)
            ),
            "reliability": samp_reliability,
            "ordering_channel": samp_channel,
        }]

    def _send_entries_to_samp(self, entries: list[dict]) -> None:
        if self._samp_sock is None or self._client_addr is None:
            return
        batches = self._samp_builder.build_batches(entries)
        now = time.monotonic()
        for datagram, records in batches:
            for record in records:
                if record['reliability'] in (SampRel.RELIABLE, SampRel.RELIABLE_ORDERED,
                                              SampRel.RELIABLE_SEQUENCED):
                    number = record['message_number']
                    if number in self._samp_resends:
                        raise RuntimeError('SA-MP message number still unacknowledged; reconnect required')
                    self._samp_resends[number] = {
                        'data': record['data'], 'sent': now,
                        'next': now + SAMP_RESEND_INTERVAL, 'retries': 0,
                    }
            try:
                self._send_to_samp(datagram)
            except OSError as exc:
                logger.warn(f'SAMP send failed; reliable frames retained for retry: {exc}')

    def _handle_samp_ack(self, ranges) -> None:
        now = time.monotonic()
        for number in list(self._samp_resends):
            if any(first <= number <= last for first, last in ranges):
                item = self._samp_resends.pop(number)
                if not item['retries']:
                    self._update_ping_from_rtt('samp', (now - item['sent']) * 1000)

    def _process_samp_resends(self) -> None:
        if self._samp_sock is None or self._client_addr is None:
            return
        now = time.monotonic()
        for number, item in list(self._samp_resends.items()):
            if now < item['next']:
                continue
            try:
                self._send_to_samp(item['data'])
            except OSError as exc:
                logger.warn(f'SAMP resend failed msg={number}: {exc}')
            item['retries'] += 1
            item['next'] = now + SAMP_RESEND_INTERVAL
            if item['retries'] in (1, 5, 15):
                logger.warn(f'SAMP waiting for ACK msg={number}, retries={item["retries"]}')
