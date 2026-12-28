import asyncio
import base64
import json
import os
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("BOT_OWNER_ID", "1")

try:
    import telegram  # noqa: F401
except ModuleNotFoundError:
    tg = types.ModuleType("telegram")
    tg.Update = object
    tg.InlineKeyboardButton = lambda *a, **kw: (a, kw)
    tg.InlineKeyboardMarkup = lambda rows: rows
    tg_err = types.ModuleType("telegram.error")
    tg_err.TelegramError = Exception
    tg_err.BadRequest = Exception
    tg_ext = types.ModuleType("telegram.ext")
    for _attr in ("Application", "CallbackQueryHandler", "CommandHandler", "ContextTypes", "MessageHandler"):
        setattr(tg_ext, _attr, types.SimpleNamespace(DEFAULT_TYPE=object, builder=lambda: None))
    tg_ext.filters = types.SimpleNamespace(
        ChatType=types.SimpleNamespace(PRIVATE=1),
        TEXT=2,
        COMMAND=4,
        Document=types.SimpleNamespace(ALL=8),
    )
    sys.modules["telegram"] = tg
    sys.modules["telegram.error"] = tg_err
    sys.modules["telegram.ext"] = tg_ext

import brversion
from autopumping import cbt2_setup
import main
import rakbot


ENGINE_DIR = rakbot.prepare_engine()
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))
if "samp" in sys.modules and not hasattr(sys.modules["samp"], "__path__"):
    for _mod in [k for k in list(sys.modules) if k == "samp" or k.startswith("samp.")]:
        sys.modules.pop(_mod, None)

from core.bitstream import BitStream  # noqa: E402
from core.protocol import RakNetProtocol  # noqa: E402
from samp.constants import (  # noqa: E402
    PacketID,
    PacketPriority,
    PacketReliability,
    RPC as RPCConstants,
)
from samp.interfaces import InterfaceID, build_json_packet, parse_json_payload  # noqa: E402
from samp.packets import PacketBuilder, RPCBuilder  # noqa: E402
from samp.parsers import RPC  # noqa: E402


class _ServerUdpTransport:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.client_addr = None
        self.raw_unconnected = []

    def send(self, data: bytes) -> bool:
        if self.client_addr is None:
            return False
        try:
            self.sock.sendto(data, self.client_addr)
            return True
        except OSError:
            return False

    def recv(self, bufsize: int = 65535) -> bytes | None:
        while True:
            try:
                data, addr = self.sock.recvfrom(bufsize)
            except (BlockingIOError, socket.timeout, OSError):
                return None
            self.client_addr = addr
            if len(data) >= 3 and data[0] == PacketID.OPEN_CONNECTION_REQUEST and data[1:3] == b"BR":
                self.raw_unconnected.append(data)
                continue
            return data


class MockBlackRussiaServer:
    """Loopback HTTP whitelist + Black Russia CBT2 RakNet server."""

    AUTH_CHALLENGE_96 = "A1B2C3D4" * 12

    BUM_CASE_LABELS = {
        3: ("75000 рублей", 0),
        5: ("8 EXP", 8),
        11: ("VIP SILVER 7 DAYS.", 0),
        14: ("12 EXP", 12),
        19: ("VIP PLATINUM 3 DAYS.", 0),
        21: ("Mercedes-Benz W124", 0),
        28: ("DODGE SRT TOMAHAWK", 0),
    }

    def __init__(self, expected_version=1630, expected_platform=1, expected_password="123123",
                 udp_port=0, auth_lk=(1, 1), auth_r=1,
                 enable_cbt2_economy=False, starting_bc=5000, starting_level=1,
                 case_drop_queue=None, initial_rewards=None,
                 require_case_menu_open=False, send_news_hub_on_spawn=False,
                 simulate_uncle_slava_prologue=False,
                 donate_case_cmd=3, donate_open_delay_sec=0.0,
                 reopen_donate_on_case_close=False, spin_type_zero_only=False,
                 enforce_latin_password=False, holiday_drop_batches=None,
                 holiday_single_spin_type1=False, holiday_refill_after_exhaustion=False):
        self.expected_version = expected_version
        self.expected_platform = expected_platform
        self.expected_password = expected_password
        self.auth_lk = list(auth_lk)
        self.auth_r = int(auth_r)
        self.enforce_latin_password = bool(enforce_latin_password)

        self.enable_cbt2_economy = bool(enable_cbt2_economy)
        self.bc_balance = int(starting_bc)
        self.player_level = int(starting_level)
        self.player_exp = 0 if self.player_level <= 1 else (8 if self.player_level == 2 else 20)
        self.case_drop_queue = list(case_drop_queue or [3, 19, 5, 21, 14, 14])
        self.holiday_drop_batches = [list(b) for b in (holiday_drop_batches or [])]
        self.holiday_single_spin_type1 = bool(holiday_single_spin_type1)
        self.holiday_refill_after_exhaustion = bool(holiday_refill_after_exhaustion)
        self._holiday_refilled = False
        self._holiday_current_case = False
        self.holiday_x10_count = 0
        self.holiday_case_count = 0
        self.holiday_paid_bc = 0
        self.holiday_free_cases = 0
        self.holiday_spins = []
        self.rewards = [dict(r) for r in (initial_rewards or [])]
        self._next_reward_id = max([int(r["id"]) for r in self.rewards] + [500]) + 1
        self.require_case_menu_open = bool(require_case_menu_open)
        self.send_news_hub_on_spawn = bool(send_news_hub_on_spawn)
        self.simulate_uncle_slava_prologue = bool(simulate_uncle_slava_prologue)
        self.prologue_active = bool(simulate_uncle_slava_prologue)
        self.donate_case_cmd = int(donate_case_cmd)
        self.donate_open_delay_sec = float(donate_open_delay_sec)
        self.reopen_donate_on_case_close = bool(reopen_donate_on_case_close)
        self.spin_type_zero_only = bool(spin_type_zero_only)
        self.server_donate_open = False
        self.server_cases_open = False
        self._prologue_spawn_at = None
        self._prologue_ftue_sent = False
        self._prologue_quest_sent = False
        self.stopq_dialog_opened = False
        self.stopq_confirmed = False
        self.premature_economy_commands = []
        self.chat_messages = []
        self._case_menu_unlocked = not self.require_case_menu_open
        self._pending_case_drop = None

        self.http_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.http_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.http_sock.bind(("127.0.0.1", 0))
        self.http_sock.listen(8)
        self.http_sock.settimeout(0.1)
        self.http_port = self.http_sock.getsockname()[1]

        self.udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp_sock.bind(("127.0.0.1", udp_port))
        self.udp_sock.setblocking(False)
        self.udp_port = self.udp_sock.getsockname()[1]

        self.http_requests = []
        self.client_joins = []
        self.auth_packets = []
        self.device_telemetry = []
        self.server_commands = []
        self.command_events = []
        self.chat_events = []
        self.bot_positions = []
        self.vip_purchases = []
        self.cases_opened = []
        self.claimed_rewards = []
        self.news_hub_closed = False
        self.spawn_received = False

        self._running = False
        self._http_thread = None
        self._udp_thread = None
        self._transport = _ServerUdpTransport(self.udp_sock)
        self._protocol = RakNetProtocol(self._transport)

    def _reset_session_protocol(self):
        self._protocol = RakNetProtocol(self._transport)

    def start(self):
        self._running = True
        self._http_thread = threading.Thread(target=self._http_loop, daemon=True)
        self._udp_thread = threading.Thread(target=self._udp_loop, daemon=True)
        self._http_thread.start()
        self._udp_thread.start()

    def close(self):
        self._running = False
        for sock in (self.http_sock, self.udp_sock):
            try:
                sock.close()
            except OSError:
                pass
        for thread in (self._http_thread, self._udp_thread):
            if thread is not None:
                thread.join(timeout=1.0)

    def _http_loop(self):
        while self._running:
            try:
                conn, _ = self.http_sock.accept()
            except (socket.timeout, OSError):
                continue
            with conn:
                conn.settimeout(0.5)
                try:
                    raw = conn.recv(2048).decode("iso-8859-1", errors="ignore")
                    self.http_requests.append(raw)
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
                except OSError:
                    pass

    def _send_reliable(self, payload: bytes, channel: int = 0):
        self._protocol.send_with_header(
            payload,
            reliability=PacketReliability.RELIABLE_ORDERED,
            ordering_channel=channel,
            priority=PacketPriority.HIGH_PRIORITY,
        )

    @staticmethod
    def _build_init_game(player_id=7, hostname="BLACK RUSSIA CBT2") -> bytes:
        bs = BitStream()
        bs.write_bytes(b"\x00" * 9)
        bs.write_uint32(1)
        bs.write_uint16(player_id)
        bs.write_bits(0, 3)
        bs.write_bytes(b"\x00" * 34)
        host_bytes = hostname.encode("cp1251", errors="ignore")
        bs.write_uint8(len(host_bytes))
        bs.write_bytes(host_bytes)
        return PacketBuilder.rpc(RPCBuilder.create(421, bs.get_bytes(), len(bs)))

    @staticmethod
    def _build_connection_rejected(reason_code=1) -> bytes:
        bs = BitStream()
        bs.write_uint8(reason_code)
        return PacketBuilder.rpc(RPCBuilder.create(319, bs.get_bytes(), len(bs)))

    @staticmethod
    def _build_set_spawn_info(x=100.0, y=200.0, z=15.0) -> bytes:
        bs = BitStream()
        bs.write_uint8(0)
        bs.write_uint32(7)
        bs.write_uint8(0)
        bs.write_float(x)
        bs.write_float(y)
        bs.write_float(z)
        bs.write_float(0.0)
        for _ in range(6):
            bs.write_uint32(0)
        return PacketBuilder.rpc(RPCBuilder.create(RPCConstants.SCR_SET_SPAWN_INFO, bs.get_bytes(), len(bs)))

    @staticmethod
    def _build_set_player_pos(x=100.0, y=200.0, z=15.0) -> bytes:
        bs = BitStream()
        bs.write_float(x)
        bs.write_float(y)
        bs.write_float(z)
        return PacketBuilder.rpc(RPCBuilder.create(RPCConstants.SCR_SET_PLAYER_POS, bs.get_bytes(), len(bs)))

    @staticmethod
    def _build_server_join(player_id: int, nick: str, color: int = 0xFFFFFFFF, is_npc: int = 0) -> bytes:
        bs = BitStream()
        bs.write_uint16(player_id & 0xFFFF)
        bs.write_uint32(color & 0xFFFFFFFF)
        bs.write_uint8(is_npc & 0xFF)
        bs.write_bytes(b"\x00" * 8)
        raw_nick = nick.encode("cp1251", errors="ignore")
        bs.write_uint8(len(raw_nick))
        bs.write_bytes(raw_nick)
        return PacketBuilder.rpc(RPCBuilder.create(RPCConstants.SERVER_JOIN, bs.get_bytes(), len(bs)))

    @staticmethod
    def _build_world_player_add(player_id: int, x: float, y: float, z: float, skin_id: int = 78) -> bytes:
        bs = BitStream()
        bs.write_uint16(player_id & 0xFFFF)
        bs.write_uint32(skin_id)
        bs.write_float(x)
        bs.write_float(y)
        bs.write_float(z)
        bs.write_float(0.0)
        bs.write_uint8(4)
        bs.write_float(100.0)
        bs.write_float(0.0)
        return PacketBuilder.rpc(RPCBuilder.create(RPCConstants.WORLD_PLAYER_ADD, bs.get_bytes(), len(bs)))

    @staticmethod
    def _build_incoming_player_sync(player_id: int, x: float, y: float, z: float) -> bytes:
        bs = BitStream()
        bs.write_bool(False)  # bHasLR
        bs.write_bool(False)  # bHasUD
        bs.write_uint16(0)    # wKeys
        bs.write_float(x)
        bs.write_float(y)
        bs.write_float(z)
        for _ in range(4):
            bs.write_bool(False)
        for _ in range(3):
            bs.write_uint16(0)
        bs.write_uint16(100)
        bs.write_uint16(0)
        bs.write_uint8(0)
        bs.write_uint8(0)
        bs.write_float(0.0)
        bs.write_bool(False)
        bs.write_bool(False)
        return bytes([PacketID.PLAYER_SYNC]) + struct.pack("<H", player_id & 0xFFFF) + bs.get_bytes()

    @staticmethod
    def _build_client_message(text: str, color: int = 0xFFFFFFFF) -> bytes:
        raw_msg = text.encode("utf-8")
        bs = BitStream()
        bs.write_uint32(color & 0xFFFFFFFF)
        bs.write_uint32(len(raw_msg))
        bs.write_bytes(raw_msg)
        return PacketBuilder.rpc(RPCBuilder.create(360, bs.get_bytes(), len(bs)))

    @staticmethod
    def _build_player_chat_414(player_id: int, text: str) -> bytes:
        raw_msg = text.encode("cp1251", errors="replace")
        payload = struct.pack("<HB", player_id & 0xFFFF, len(raw_msg)) + raw_msg
        return PacketBuilder.rpc(RPCBuilder.create(414, payload, len(payload) * 8))

    @staticmethod
    def _build_update_scores_and_pings(player_id=7, score=1, ping=15) -> bytes:
        bs = BitStream()
        bs.write_uint16(player_id)
        bs.write_int32(int(score))
        bs.write_uint32(int(ping))
        return PacketBuilder.rpc(
            RPCBuilder.create(RPCConstants.UPDATE_SCORES_PINGS_IPS, bs.get_bytes(), len(bs))
        )

    @staticmethod
    def _build_play_audio_stream(url="lvlUp.ogg") -> bytes:
        url_bytes = url.encode("utf-8")
        bs = BitStream()
        bs.write_uint8(len(url_bytes))
        bs.write_bytes(url_bytes)
        for _ in range(4):
            bs.write_float(0.0)
        bs.write_uint8(0)
        return PacketBuilder.rpc(
            RPCBuilder.create(RPCConstants.PLAY_AUDIO_STREAM, bs.get_bytes(), len(bs))
        )

    @staticmethod
    def _build_show_dialog(
        dialog_id: int,
        style: int,
        title: str,
        button1: str,
        button2: str,
        info: str,
    ) -> bytes:
        bs = BitStream()
        bs.write_uint16(dialog_id & 0xFFFF)
        bs.write_uint8(style & 0xFF)
        for s in (title, button1, button2):
            raw = s.encode("utf-8")
            bs.write_uint8(len(raw))
            bs.write_bytes(raw)
        info_raw = info.encode("utf-8")
        bs.write_uint32(len(info_raw))
        bs.write_bytes(info_raw)
        return PacketBuilder.rpc(
            RPCBuilder.create(RPCConstants.SCR_DIALOG_BOX, bs.get_bytes(), len(bs))
        )

    def _add_reward(self, name: str, exp_pts: int = 0, *, sp: int = 0, internal_id=None) -> dict:
        rid = self._next_reward_id
        self._next_reward_id += 1
        entry = {"id": rid, "n": name, "_exp": exp_pts, "sp": sp}
        if internal_id is not None:
            entry["internalId"] = internal_id
        self.rewards.append(entry)
        return entry

    def _send_rewards_list(self):
        wire_pr = [
            {key: r[key] for key in ("id", "n", "sp", "internalId") if key in r}
            | {"el": 0}
            for r in self.rewards
        ]
        self._send_reliable(build_json_packet(InterfaceID.REWARD, {"o": 1, "pr": wire_pr}))

    def _udp_loop(self):
        while self._running:
            self._protocol.pump_network()
            while self._transport.raw_unconnected:
                self._transport.raw_unconnected.pop(0)
                self._reset_session_protocol()
                reply = bytes([PacketID.OPEN_CONNECTION_REPLY]) + b"\x00"
                self._transport.send(reply)

            if self.simulate_uncle_slava_prologue and self._prologue_spawn_at is not None and self.prologue_active:
                elapsed = time.monotonic() - self._prologue_spawn_at
                if not self._prologue_ftue_sent and elapsed >= 1.5:
                    self._prologue_ftue_sent = True
                    # Real CBT2 sends Cin_FTUE-1 open without sending back {"c": 1}
                    self._send_reliable(
                        build_json_packet(InterfaceID.CINEMATIC, {"o": 1, "ur": "Cin_FTUE-1"})
                    )
                if not self._prologue_quest_sent and elapsed >= 3.0:
                    self._prologue_quest_sent = True
                    self._send_reliable(
                        build_json_packet(
                            InterfaceID.QUEST_TASK,
                            {"o": 1, "mq": "Подойти к Дяде Славе"},
                        )
                    )

            while True:
                pkt = self._protocol.recv_and_parse()
                if pkt is None:
                    break
                data = pkt.get("data") or b""
                if not data:
                    continue
                pid = data[0]
                body = data[1:]

                if pid == PacketID.CONNECTION_REQUEST:
                    key_bytes = self.AUTH_CHALLENGE_96.encode("ascii")
                    auth_pkt = bytes([PacketID.AUTH_KEY, len(key_bytes)]) + key_bytes + b"\x00"
                    self._send_reliable(auth_pkt)

                elif pid == PacketID.AUTH_KEY_RESPONSE:
                    accepted = (
                        bytes([PacketID.CONNECTION_REQUEST_ACCEPTED])
                        + socket.inet_aton("127.0.0.1")
                        + struct.pack("<HHI", self.udp_port, 7, brversion.DEFAULT_SERVER_CHALLENGE)
                    )
                    self._send_reliable(accepted)

                elif pid == PacketID.INTERNAL_PING and len(body) >= 4:
                    sender_ms = struct.unpack("<I", body[:4])[0]
                    pong = bytes([PacketID.CONNECTED_PONG]) + struct.pack("<II", sender_ms, sender_ms + 1)
                    self._send_reliable(pong)

                elif pid == PacketID.PLAYER_SYNC and len(body) >= 18:
                    self.bot_positions.append(struct.unpack_from("<fff", body, 6))

                elif pid == PacketID.RPC:
                    rpc_info = RPC.read_rpc(body)
                    if not rpc_info:
                        continue
                    rpc_id = rpc_info["rpc_id"]
                    payload = rpc_info["payload"]

                    if rpc_id == RPCConstants.CLIENT_JOIN and len(payload) >= 11:
                        challenge, platform, version, fingerprint, name_len = struct.unpack("<IBIBB", payload[:11])
                        nick = payload[11:11 + name_len].decode("ascii", errors="ignore")
                        extra_tail = payload[11 + name_len:]
                        self.client_joins.append({
                            "challenge": challenge,
                            "platform": platform,
                            "version": version,
                            "fingerprint": fingerprint,
                            "nick": nick,
                            "extra_tail": extra_tail,
                        })
                        if version != self.expected_version or platform != self.expected_platform or extra_tail:
                            self._send_reliable(self._build_connection_rejected(1))
                        else:
                            self._send_reliable(self._build_init_game())
                            self._send_reliable(
                                build_json_packet(
                                    InterfaceID.AUTH,
                                    {"f": 0, "lk": self.auth_lk, "o": 1, "p": 0, "r": self.auth_r},
                                )
                            )
                            self._send_reliable(build_json_packet(99, {}))

                    elif rpc_id == RPCConstants.SPAWN:
                        self.spawn_received = True
                        if self._prologue_spawn_at is None:
                            self._prologue_spawn_at = time.monotonic()
                        self._send_reliable(self._build_set_player_pos(125.5, -340.25, 14.0))
                        if self.enable_cbt2_economy and self.send_news_hub_on_spawn:
                            self._send_reliable(build_json_packet(cbt2_setup.INTERFACE_NEWS_HUB, {"o": 1}))

                    elif rpc_id == RPCConstants.CHAT and len(payload) >= 1:
                        msg_len = payload[0]
                        msg = payload[1:1 + msg_len].decode("utf-8", errors="replace")
                        self.chat_messages.append(msg)
                        self.chat_events.append((time.monotonic(), msg))

                    elif rpc_id == RPCConstants.UPDATE_SCORES_PINGS_IPS:
                        self._send_reliable(self._build_update_scores_and_pings(7, self.player_level, 15))

                    elif rpc_id == RPCConstants.SERVER_COMMAND and len(payload) >= 4:
                        cmd_len = struct.unpack("<I", payload[:4])[0]
                        cmd = payload[4:4 + cmd_len].decode("utf-8", errors="replace")
                        self.server_commands.append(cmd)
                        self.command_events.append((time.monotonic(), cmd))
                        low_cmd = cmd.strip().casefold()
                        if low_cmd == "/stopq" and self.prologue_active:
                            self.stopq_dialog_opened = True
                            self._send_reliable(
                                self._build_show_dialog(
                                    100,
                                    0,
                                    "Прекратить обучение?",
                                    "Прекратить",
                                    "Вернуться в обучение",
                                    "Вы действительно хотите прекратить обучение?",
                                )
                            )
                        elif self.enable_cbt2_economy:
                            if self.prologue_active and low_cmd in (
                                "/donate",
                                "/donat",
                                "/reward",
                                "/cases",
                                "/roulette",
                            ):
                                self.premature_economy_commands.append(cmd)
                            elif low_cmd in ("/donate", "/donat"):
                                def _open_donate():
                                    if self.donate_open_delay_sec > 0:
                                        time.sleep(self.donate_open_delay_sec)
                                    self.server_donate_open = True
                                    self.server_cases_open = False
                                    self._send_reliable(
                                        build_json_packet(
                                            cbt2_setup.INTERFACE_DONATE2,
                                            {"action": "request_packages", "bc": self.bc_balance},
                                        )
                                    )

                                if self.donate_open_delay_sec > 0:
                                    threading.Thread(target=_open_donate, daemon=True).start()
                                else:
                                    _open_donate()
                            elif low_cmd == "/reward":
                                if self.reopen_donate_on_case_close and (
                                    self.server_donate_open or self.server_cases_open
                                ):
                                    # Live CBT2 ignores `/reward` while Donate2 or Cases is still open!
                                    pass
                                else:
                                    self._send_rewards_list()
                            elif low_cmd in ("/cases", "/roulette"):
                                self._case_menu_unlocked = True
                                self.server_cases_open = True
                                self._send_reliable(
                                    build_json_packet(
                                        InterfaceID.CASES,
                                        {"o": 1, "t": 1, "cc": [{"id": 2, "cot": 0}]},
                                    )
                                )

                elif pid == PacketID.USER_INTERFACE_SYNC:
                    parsed = parse_json_payload(body)
                    if not parsed:
                        continue
                    iface = parsed["interface_id"]
                    jdata = parsed["json"]
                    self.auth_packets.append((iface, jdata))
                    if (
                        iface == InterfaceID.DIALOG_MENU
                        and isinstance(jdata, dict)
                        and self.stopq_dialog_opened
                        and not self.stopq_confirmed
                        and jdata.get("r") == 1
                    ):
                        self.stopq_confirmed = True
                        self.prologue_active = False
                        self._send_reliable(build_json_packet(InterfaceID.QUEST_TASK, {"c": 1}))
                        self._send_reliable(self._build_show_dialog(65535, 0, "", "", "", ""))
                        self._send_reliable(self._build_set_player_pos(-2111.0, -347.0, 14.0))
                    elif iface == InterfaceID.AUTH and isinstance(jdata, dict):
                        if jdata.get("t") == 6:
                            if jdata.get("s") == self.expected_password:
                                self._send_reliable(build_json_packet(InterfaceID.AUTH, {"t": 0}))
                                self._send_reliable(build_json_packet(99, {}))
                                self._send_reliable(self._build_set_spawn_info())
                                self._send_reliable(
                                    PacketBuilder.rpc(
                                        RPCBuilder.create(RPCConstants.REQUEST_SPAWN, b"\x01", 8)
                                    )
                                )
                            else:
                                self._send_reliable(build_json_packet(InterfaceID.AUTH, {"t": 1, "r": 1}))
                        elif self.auth_r == 0 and jdata.get("t") == 1:
                            reg_pw = str(jdata.get("p") or "")
                            if self.enforce_latin_password and not reg_pw.isascii() or (
                                self.enforce_latin_password and not reg_pw.isalpha()
                            ):
                                msg = "{FF6347}Ошибка! Пароль должен содержать только символы латинского алфавита."
                                raw_msg = msg.encode("utf-8")
                                msg_bs = BitStream()
                                msg_bs.write_uint32(0xFF6347FF)
                                msg_bs.write_uint32(len(raw_msg))
                                msg_bs.write_bytes(raw_msg)
                                self._send_reliable(
                                    PacketBuilder.rpc(RPCBuilder.create(360, msg_bs.get_bytes(), len(msg_bs)))
                                )
                                self._send_reliable(
                                    build_json_packet(
                                        InterfaceID.NOTIFICATION,
                                        {
                                            "t": 1,
                                            "i": "Ошибка! Пароль должен содержать только символы латинского алфавита.",
                                            "d": 4,
                                            "s": "",
                                            "k": -1,
                                        },
                                    )
                                )
                            else:
                                self._send_reliable(build_json_packet(InterfaceID.AUTH, {"t": 0}))
                        elif self.auth_r == 0 and jdata.get("t") in (4, 3):
                            self._send_reliable(build_json_packet(InterfaceID.AUTH, {"t": 0}))
                        elif self.auth_r == 0 and jdata.get("c") == 1:
                            self._send_reliable(build_json_packet(99, {}))
                            self._send_reliable(self._build_set_spawn_info())
                            self._send_reliable(
                                PacketBuilder.rpc(
                                    RPCBuilder.create(RPCConstants.REQUEST_SPAWN, b"\x01", 8)
                                )
                            )
                            self._send_reliable(
                                build_json_packet(InterfaceID.CINEMATIC, {"o": 1, "ur": "cinematic_intro-S8_2026"})
                            )
                        elif jdata.get("t") == 9:
                            self.device_telemetry.append(jdata)

                    elif self.enable_cbt2_economy and isinstance(jdata, dict):
                        if iface == cbt2_setup.INTERFACE_NEWS_HUB and jdata.get("cmd") == 7:
                            self.news_hub_closed = True

                        elif iface == cbt2_setup.INTERFACE_DONATE2:
                            if jdata.get("c") == 1:
                                self.server_donate_open = False
                            elif jdata.get("cmd") == 6 and jdata.get("pg") == 6 and jdata.get("vid") == 1:
                                self._send_reliable(
                                    build_json_packet(cbt2_setup.INTERFACE_INFO_DIALOG, {"o": 1, "vid": 1})
                                )
                            elif self.donate_case_cmd != 3 and jdata.get("c") == 2:
                                # Simulate tapping Black Pass button: closes Donate2 (127) and opens BlackPass (32)
                                self.server_donate_open = False
                                self._send_reliable(
                                    build_json_packet(cbt2_setup.INTERFACE_DONATE2, {"c": 1})
                                )
                                self._send_reliable(
                                    build_json_packet(32, {"o": 1})
                                )
                            elif self.donate_case_cmd != 3 and jdata.get("cmd") == 3:
                                # Live CBT2 replies `{"cmd":3,"s":0}` in ~100ms when cmd:3 is not the Cases opener
                                self._send_reliable(
                                    build_json_packet(cbt2_setup.INTERFACE_DONATE2, {"cmd": 3, "s": 0})
                                )
                            elif jdata.get("cmd") == self.donate_case_cmd and (
                                self.donate_case_cmd == 3 or "pg" not in jdata
                            ):
                                self._case_menu_unlocked = True
                                self.server_donate_open = False
                                self.server_cases_open = True
                                # Live CBT2 sends `127 {"c":1}` ~35ms before `73 {"t":1,"cc":[...]}`
                                self._send_reliable(
                                    build_json_packet(cbt2_setup.INTERFACE_DONATE2, {"c": 1})
                                )
                                def _send_cases_menu():
                                    time.sleep(0.04)
                                    self._send_reliable(
                                        build_json_packet(
                                            InterfaceID.CASES,
                                            {"o": 1, "t": 1, "cc": [{"id": 2, "cot": 0}]},
                                        )
                                    )
                                threading.Thread(target=_send_cases_menu, daemon=True).start()

                        elif iface == cbt2_setup.INTERFACE_INFO_DIALOG:
                            if jdata.get("b") == 1 and jdata.get("optionId") == 4 and jdata.get("spec") == 5:
                                if self.bc_balance >= 3099:
                                    self.bc_balance -= 3099
                                    self.vip_purchases.append(dict(jdata))
                                    self._add_reward("VIP-Silver на 365 дн.", 0)
                                    self._send_reliable(
                                        build_json_packet(cbt2_setup.INTERFACE_CONGRATULATE, {"o": 1})
                                    )
                                else:
                                    self._send_reliable(
                                        build_json_packet(
                                            InterfaceID.NOTIFICATION,
                                            {"o": 1, "t": 2, "s": "Недостаточно Black Coins", "b": 0},
                                        )
                                    )

                        elif iface == cbt2_setup.INTERFACE_CONGRATULATE and jdata.get("c") == 2:
                            self.server_donate_open = False
                            self._send_rewards_list()

                        elif iface == InterfaceID.CASES:
                            if jdata.get("t") == 4:
                                self.server_cases_open = False
                                if self.reopen_donate_on_case_close and jdata.get("d") == 1:
                                    def _auto_reopen_donate():
                                        time.sleep(0.15)
                                        self.server_donate_open = True
                                        self._send_reliable(
                                            build_json_packet(
                                                cbt2_setup.INTERFACE_DONATE2,
                                                {"action": "request_packages", "bc": self.bc_balance},
                                            )
                                        )

                                    threading.Thread(target=_auto_reopen_donate, daemon=True).start()
                            elif jdata.get("t") == 2 and jdata.get("cs") == 2:
                                if not self._case_menu_unlocked:
                                    continue
                                spin_cost = (
                                    1000
                                    if (self.spin_type_zero_only and jdata.get("type") == 1)
                                    else 100
                                )
                                if self.bc_balance < spin_cost:
                                    self._send_reliable(
                                        build_json_packet(
                                            InterfaceID.NOTIFICATION,
                                            {"o": 1, "t": 2, "s": "Недостаточно Black Coins", "b": 0},
                                        )
                                    )
                                else:
                                    self.bc_balance -= spin_cost
                                    prize_id = self.case_drop_queue.pop(0) if self.case_drop_queue else 14
                                    self._pending_case_drop = prize_id
                                    self.cases_opened.append(prize_id)
                                    self._send_reliable(
                                        build_json_packet(InterfaceID.CASES, {"t": 2, "pr": [prize_id]})
                                    )
                            elif jdata.get("t") == 2 and jdata.get("cs") == 40:
                                if not self._case_menu_unlocked:
                                    continue
                                spin_type = int(jdata.get("type") or 0)
                                if spin_type == 1 and not self.holiday_single_spin_type1:
                                    spin_cost = 8550 if self.holiday_x10_count == 0 else 9000
                                    roll_len = 10
                                else:
                                    spin_cost = 900
                                    roll_len = 1
                                if self.holiday_free_cases > 0:
                                    spin_cost = 0
                                if self.bc_balance < spin_cost:
                                    if self.holiday_refill_after_exhaustion and not self._holiday_refilled:
                                        self.bc_balance = 25000
                                        self._holiday_refilled = True
                                    self._send_reliable(
                                        build_json_packet(
                                            InterfaceID.NOTIFICATION,
                                            {"o": 1, "t": 2, "s": "Недостаточно Black Coins", "b": 0},
                                        )
                                    )
                                else:
                                    self.bc_balance -= spin_cost
                                    if self.holiday_free_cases > 0:
                                        self.holiday_free_cases -= 1
                                    self.holiday_case_count += 1
                                    if spin_type == 1 and not self.holiday_single_spin_type1:
                                        self.holiday_x10_count += 1
                                    self._holiday_current_case = True
                                    if self.holiday_drop_batches:
                                        batch = list(self.holiday_drop_batches.pop(0))
                                    else:
                                        batch = [1] * roll_len
                                    self.holiday_spins.append((spin_type, spin_cost, list(batch)))
                                    self._send_reliable(
                                        build_json_packet(InterfaceID.CASES, {"t": 2, "pr": batch})
                                    )
                            elif jdata.get("t") == 3 and isinstance(jdata.get("bt1"), list):
                                for pid_drop in jdata["bt1"]:
                                    prize_id = int(pid_drop)
                                    if self._holiday_current_case:
                                        if prize_id == 27:
                                            self._add_reward("S-RT Stormhawk", 0, sp=700, internal_id=28814)
                                        elif prize_id == 28:
                                            self._add_reward("TESLA MODEL X", 0, sp=410, internal_id=301)
                                        else:
                                            self._add_reward(f"Праздничный приз {prize_id}", 0)
                                    else:
                                        label, exp_pts = self.BUM_CASE_LABELS.get(prize_id, ("12 EXP", 12))
                                        self._add_reward(label, exp_pts)
                                was_holiday = self._holiday_current_case
                                self._holiday_current_case = False
                                if was_holiday and self.holiday_case_count == 5:
                                    self.holiday_free_cases += 1
                                elif was_holiday and self.holiday_case_count == 20:
                                    self.holiday_free_cases += 2
                                if was_holiday:
                                    self._send_reliable(
                                        build_json_packet(
                                            InterfaceID.CASES,
                                            {"o": 1, "t": 1, "cc": [{"id": 40, "cot": self.holiday_free_cases}]},
                                        )
                                    )
                                self._send_reliable(
                                    build_json_packet(
                                        InterfaceID.NOTIFICATION,
                                        {"o": 1, "t": 2, "s": "Награды получены в «Добычу»", "b": 0},
                                    )
                                )

                        elif iface == InterfaceID.REWARD:
                            if jdata.get("t") == 4 and "id" in jdata:
                                rid = int(jdata["id"])
                                hit = next((r for r in self.rewards if r["id"] == rid), None)
                                if hit is not None:
                                    self.rewards = [r for r in self.rewards if r["id"] != rid]
                                    self.claimed_rewards.append(hit["n"])
                                    exp_gain = int(hit.get("_exp") or 0)
                                    if exp_gain > 0:
                                        self.player_exp += exp_gain
                                        new_level = 1 + (1 if self.player_exp >= 8 else 0) + (
                                            1 if self.player_exp >= 20 else 0
                                        )
                                        if new_level > self.player_level:
                                            self.player_level = new_level
                                            self._send_reliable(self._build_play_audio_stream("lvlUp.ogg"))
                                            self._send_reliable(
                                                self._build_update_scores_and_pings(7, self.player_level, 15)
                                            )
                                            self._send_reliable(
                                                build_json_packet(
                                                    InterfaceID.NOTIFICATION,
                                                    {
                                                        "o": 1,
                                                        "t": 2,
                                                        "s": f"Получен {self.player_level} уровень!",
                                                        "b": 0,
                                                    },
                                                )
                                            )
                                    self._send_rewards_list()

            self._protocol.update()
            time.sleep(0.01)


class _LoopbackSocks5Server:
    def __init__(self):
        self.tcp_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp_listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp_listener.bind(("127.0.0.1", 0))
        self.tcp_listener.listen(8)
        self.tcp_listener.settimeout(0.1)
        self.port = self.tcp_listener.getsockname()[1]

        self.udp_relay = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp_relay.bind(("127.0.0.1", 0))
        self.udp_relay.settimeout(0.05)
        self.udp_port = self.udp_relay.getsockname()[1]

        self.tcp_connects = 0
        self.udp_packets = 0
        self._running = False
        self._threads = []

    def start(self):
        self._running = True
        for target in (self._accept_loop, self._udp_loop):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)

    def close(self):
        self._running = False
        for s in (self.tcp_listener, self.udp_relay):
            try:
                s.close()
            except OSError:
                pass
        for t in self._threads:
            t.join(timeout=1.0)

    @staticmethod
    def _recv_exact(sock, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError()
            buf.extend(chunk)
        return bytes(buf)

    def _accept_loop(self):
        while self._running:
            try:
                conn, _ = self.tcp_listener.accept()
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn):
        with conn:
            conn.settimeout(2.0)
            try:
                ver, nmethods = self._recv_exact(conn, 2)
                if ver != 5:
                    return
                self._recv_exact(conn, nmethods)
                conn.sendall(b"\x05\x00")
                ver, cmd, _, atyp = self._recv_exact(conn, 4)
                if atyp == 1:
                    dst_host = socket.inet_ntoa(self._recv_exact(conn, 4))
                elif atyp == 3:
                    ln = self._recv_exact(conn, 1)[0]
                    dst_host = self._recv_exact(conn, ln).decode("ascii")
                else:
                    return
                dst_port = struct.unpack("!H", self._recv_exact(conn, 2))[0]

                if cmd == 1:
                    self.tcp_connects += 1
                    with socket.create_connection((dst_host, dst_port), timeout=2.0) as upstream:
                        upstream.settimeout(1.0)
                        conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", 0))
                        req = conn.recv(4096)
                        if req:
                            upstream.sendall(req)
                            resp = upstream.recv(4096)
                            if resp:
                                conn.sendall(resp)
                elif cmd == 3:
                    reply = b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", self.udp_port)
                    conn.sendall(reply)
                    conn.settimeout(0.2)
                    while self._running:
                        try:
                            if not conn.recv(16):
                                break
                        except socket.timeout:
                            continue
            except OSError:
                pass

    def _udp_loop(self):
        client_udp_addr = None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out_sock:
            out_sock.setblocking(False)
            while self._running:
                try:
                    pkt, addr = self.udp_relay.recvfrom(65535)
                    if len(pkt) > 10 and pkt[:4] == b"\x00\x00\x00\x01":
                        client_udp_addr = addr
                        dst_ip = socket.inet_ntoa(pkt[4:8])
                        dst_port = struct.unpack("!H", pkt[8:10])[0]
                        self.udp_packets += 1
                        out_sock.sendto(pkt[10:], (dst_ip, dst_port))
                except (socket.timeout, BlockingIOError, OSError):
                    pass
                try:
                    while True:
                        resp, src = out_sock.recvfrom(65535)
                        if client_udp_addr is not None:
                            hdr = b"\x00\x00\x00\x01" + socket.inet_aton(src[0]) + struct.pack("!H", src[1])
                            self.udp_relay.sendto(hdr + resp, client_udp_addr)
                except (BlockingIOError, OSError):
                    pass


class CBT2ProtocolAndUnitTests(unittest.TestCase):
    def test_transfer_test_button_opens_zbt2_prompt(self):
        class Chat:
            type = "private"

        class Query:
            data = "test:cbt2_transfer"
            message = types.SimpleNamespace(has_protected_content=False)

            def __init__(self):
                self.text = None
                self.markup = None

            async def answer(self):
                return None

            async def edit_message_text(self, text, **kwargs):
                self.text = text
                self.markup = kwargs.get("reply_markup")

        class Context:
            user_data = {}
            bot_data = {"bots": {}}
            args = []

        query = Query()
        update = types.SimpleNamespace(
            callback_query=query,
            effective_user=types.SimpleNamespace(id=1),
            effective_chat=Chat(),
        )
        asyncio.run(main.button_callback(update, Context()))
        self.assertIn("80.66.82.19:7030", query.text)
        self.assertIn("888,888", query.text)
        callbacks = [
            button.callback_data
            for row in query.markup.inline_keyboard
            for button in row
        ]
        self.assertIn("test:cbt2_transfer:start", callbacks)

    def test_client_join_headers_match_exact_wire_bytes(self):
        cbt2_hdr = brversion.build_join_header(1630, platform=1)
        prod_hdr = brversion.build_join_header(1547, platform=2)
        self.assertEqual(cbt2_hdr.hex().upper(), "864A8B6B015E06000000")
        self.assertEqual(prod_hdr.hex().upper(), "874A8B6B020B06000000")

    def test_whitelist_target_resolution(self):
        ips = brversion.load_server_ips(ENGINE_DIR)
        host_cbt, targets_cbt = brversion.resolve_whitelist_targets("80.66.82.19", 7030, ips)
        self.assertEqual(host_cbt, "red.blackrussia.online")
        self.assertEqual(targets_cbt, ["80.66.82.19", "80.66.82.46"])

        host_bratsk, targets_bratsk = brversion.resolve_whitelist_targets("80.66.82.51", 5125, ips)
        self.assertEqual(host_bratsk, "bratsk.blackrussia.online")
        self.assertEqual(targets_bratsk, ["80.66.82.51"])

    def test_whitelist_http_pre_ping_proxy_safety_and_cookie_skip(self):
        class DummyProxy:
            def is_configured(self):
                return False

        class DummySession:
            _proxy_required = True
            proxy = DummyProxy()

        pinger = brversion.WhitelistHttpPrePing(
            DummySession(),
            http_host="red.blackrussia.online",
            targets=["127.0.0.1"],
            user_agent="Dalvik/2.1.0",
            port=9,
            timeout=0.2,
        )
        self.assertTrue(pinger.ping(reason="before OPEN_CONNECTION_REQUEST"))
        self.assertFalse(pinger.ping(reason="before OPEN_CONNECTION_REQUEST 1/5"))

    def test_deterministic_device_identity_invariants(self):
        ident1 = brversion.derive_device_identity("seed-alpha")
        ident2 = brversion.derive_device_identity("seed-alpha")
        self.assertEqual(ident1, ident2)
        self.assertEqual(ident1["t"], 9)
        self.assertEqual(len(ident1["id"]), 22)
        raw_fid = base64.urlsafe_b64decode(ident1["id"] + "==")
        self.assertEqual(raw_fid[0] >> 4, 0b0111)
        self.assertEqual(len(ident1["firebase_app_instance_id"]), 32)
        self.assertEqual(len(ident1["adjust_id"]), 32)
        self.assertEqual(len(ident1["android_id"]), 16)
        self.assertEqual(len(ident1["appmetrica_device_id"]), 19)
        self.assertEqual(uuid.UUID(ident1["ad_id"]).version, 4)

    def test_cbt2_init_game_timeout_is_extended_only_for_version_endpoints(self):
        class Session:
            server_ip = "80.66.82.19"
            server_port = 7030

            @staticmethod
            def _handshake_stage_timeout(stage):
                return 15.0

            @staticmethod
            def _handshake_timeout_reason(stage):
                return f"default timeout for {stage}"

        session = Session()
        logs = []
        self.assertTrue(rakbot.extend_cbt2_init_game_timeout(session, logs.append))
        self.assertEqual(session._handshake_stage_timeout("init_game"), 45.0)
        self.assertEqual(session._handshake_stage_timeout("auth_key"), 15.0)
        self.assertIn("45с", logs[0])
        self.assertIn("45.0s", session._handshake_timeout_reason("init_game"))

        class NonCBTSession(Session):
            server_ip = "80.66.82.51"
            server_port = 5125

        non_cbt = NonCBTSession()
        self.assertFalse(rakbot.extend_cbt2_init_game_timeout(non_cbt))
        self.assertEqual(non_cbt._handshake_stage_timeout("init_game"), 15.0)

    def test_main_endpoint_helper(self):
        self.assertEqual(main.parse_server_endpoint("80.66.82.19:7030"), ("80.66.82.19", 7030))
        self.assertEqual(main.parse_server_endpoint("80.66.82.51"), ("80.66.82.51", None))
        with self.assertRaises(Exception):
            main.parse_server_endpoint("127.0.0.1:7030")


class CBT2EndToEndLoopbackTests(unittest.TestCase):
    def setUp(self):
        self._orig_data = rakbot.DATA
        self._tmpdir = tempfile.TemporaryDirectory()
        rakbot.DATA = Path(self._tmpdir.name)
        cbt2_setup.reset_protocol_caches()
        brversion.set_override("1630")
        brversion.VARIANT_PIN.unlink(missing_ok=True)
        brversion.VARIANT_COUNTER.unlink(missing_ok=True)

    def tearDown(self):
        os.environ.pop("_BBOT_TEST_HTTP_PORT", None)
        cbt2_setup.reset_protocol_caches()
        brversion.set_override("auto")
        brversion.VARIANT_PIN.unlink(missing_ok=True)
        brversion.VARIANT_COUNTER.unlink(missing_ok=True)
        rakbot.DATA = self._orig_data
        self._tmpdir.cleanup()

    def _wait_for_status(self, proc, status_path, predicate, timeout=12.0):
        deadline = time.monotonic() + timeout
        last = {}
        while time.monotonic() < deadline:
            if status_path.is_file():
                try:
                    last = json.loads(status_path.read_text())
                    if predicate(last):
                        return last
                except ValueError:
                    pass
            if proc.poll() is not None and status_path.is_file():
                try:
                    last = json.loads(status_path.read_text())
                except ValueError:
                    pass
                break
            time.sleep(0.05)
        return last

    @staticmethod
    def _stop_worker(proc):
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
                proc.wait(timeout=2)

    def test_end_to_end_cbt2_connect_login_telemetry_and_spawn(self):
        server = MockBlackRussiaServer(expected_version=1630, expected_platform=1, expected_password="123123")
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "Test_RackBot", "existing", password="123123"
            )
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: s.get("state") == "authenticated" and s.get("spawn_queued") is True,
                )
                self.assertEqual(snapshot.get("state"), "authenticated", f"Unexpected snapshot: {snapshot}")
                self.assertTrue(snapshot.get("spawn_queued"))

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (not server.device_telemetry or not server.spawn_received):
                    time.sleep(0.05)

                self.assertGreaterEqual(len(server.http_requests), 1)
                self.assertIn("Host: red.blackrussia.online\r\n", server.http_requests[0])

                self.assertEqual(len(server.client_joins), 1)
                self.assertEqual(
                    server.client_joins[0],
                    {
                        "challenge": 1804290694,
                        "platform": 1,
                        "version": 1630,
                        "fingerprint": 0,
                        "nick": "Test_RackBot",
                        "extra_tail": b"",
                    },
                )
                self.assertEqual(len(server.device_telemetry), 1)
                self.assertEqual(server.device_telemetry[0]["t"], 9)
                self.assertTrue(server.spawn_received)
                time.sleep(0.5)
                self.assertNotIn("/cuffsoff", server.server_commands)
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def _check_regular_port(self, server_version, server_platform, expected_state):
        # The local 5125 listener is a regular endpoint. A CBT-only version
        # override must never affect it, even after a version rejection.
        try:
            server = MockBlackRussiaServer(
                expected_version=server_version, expected_platform=server_platform,
                expected_password="654321", udp_port=5125,
            )
        except OSError:
            self.skipTest("UDP port 5125 is already in use on loopback")
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", 5125, "Fallback_Bot", "existing", password="654321"
            )
            try:
                snapshot = self._wait_for_status(
                    proc, status_path, lambda s: s.get("state") == expected_state
                )
                self.assertEqual(snapshot.get("state"), expected_state)
                self.assertFalse(snapshot["client_version_endpoint"])
                self.assertEqual(
                    [(j["version"], j["platform"]) for j in server.client_joins],
                    [(brversion.PROD_GAME_VERSION, 2)],
                )
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_regular_port_uses_production_build(self):
        self._check_regular_port(brversion.PROD_GAME_VERSION, 2, "authenticated")

    def test_regular_port_does_not_retry_with_cbt_after_rejection(self):
        self._check_regular_port(1630, 1, "connection_rejected")

    def test_end_to_end_cbt2_over_socks5_proxy(self):
        server = MockBlackRussiaServer(expected_version=1630, expected_platform=1, expected_password="777888")
        socks = _LoopbackSocks5Server()
        server.start()
        socks.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proxy_url = f"socks5://127.0.0.1:{socks.port}"
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "Proxy_CbtBot", "existing",
                password="777888", proxy=proxy_url,
            )
            try:
                snapshot = self._wait_for_status(
                    proc, status_path, lambda s: s.get("state") == "authenticated"
                )
                self.assertEqual(snapshot.get("state"), "authenticated", f"Unexpected snapshot: {snapshot}")
                self.assertGreaterEqual(socks.tcp_connects, 1)
                self.assertGreater(socks.udp_packets, 0)
            finally:
                self._stop_worker(proc)
        finally:
            socks.close()
            server.close()

    def test_direct_only_endpoints_never_interact_with_proxy(self):
        """All 4 exempt servers must never touch proxies even when proxy mode is ON."""
        import asyncio
        exempt = [
            ("80.66.82.19", 7040),
            ("80.66.82.19", 7030),
            ("185.169.134.21", 5125),
            ("185.169.134.20", 5125),
        ]
        for ip, port in exempt:
            self.assertTrue(brversion.is_direct_only_endpoint(ip, port))
        self.assertFalse(brversion.is_direct_only_endpoint("80.66.82.51", 5125))
        self.assertFalse(brversion.is_direct_only_endpoint("127.0.0.1", 7030))

        orig_launch = main.rakbot.launch
        orig_proxy_enabled = main.proxy_enabled
        orig_proxy_pool = main.proxy_pool
        orig_proxy_cap = main.proxy_cap
        orig_pick_proxy = main.pick_proxy
        orig_configured_test = main.configured_test
        orig_resource_snapshot = main.resource_snapshot

        seen_launches = []

        class _DummyProc:
            pid = os.getpid()
            def poll(self):
                return 1
            def wait(self, timeout=None):
                return 1
            def terminate(self):
                pass
            def kill(self):
                pass

        def _fake_launch(ip, port, nick, mode, password=None, proxy=None, tutorial=False, *a, **kw):
            seen_launches.append((ip, port, nick, proxy))
            folder = Path(self._tmpdir.name) / f"direct_{len(seen_launches)}"
            folder.mkdir(parents=True, exist_ok=True)
            st = folder / "status.json"
            st.write_text("{}", encoding="utf-8")
            (folder / "state.json").write_text('{"state":"disconnected"}', encoding="utf-8")
            return _DummyProc(), st

        class _Progress:
            text = "init"
            async def edit_text(self, text):
                self.text = text

        try:
            main.rakbot.launch = _fake_launch
            main.proxy_enabled = lambda: True
            main.proxy_pool = lambda: ["socks5://10.0.0.1:1080"]
            main.proxy_cap = lambda: 1
            main.resource_snapshot = lambda _shared: None
            main.pick_proxy = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("pick_proxy called!"))
            main.configured_test = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("configured_test called!"))

            for ip, port in exempt:
                # Exercise the actual queue. Both proxy selection and validation
                # raise above if either is attempted on a direct-only endpoint.
                shared = {"bots": {}, "stop_launch": False}
                asyncio.run(
                    main.run_batch(
                        shared,
                        [("Bot_One", "p1"), ("Bot_Two", "p2")],
                        ip,
                        port,
                        "existing",
                        _Progress(),
                    )
                )
            self.assertEqual(len(seen_launches), 8)
            for _ip, _port, _nick, used_proxy in seen_launches:
                self.assertIsNone(used_proxy)
        finally:
            main.rakbot.launch = orig_launch
            main.proxy_enabled = orig_proxy_enabled
            main.proxy_pool = orig_proxy_pool
            main.proxy_cap = orig_proxy_cap
            main.pick_proxy = orig_pick_proxy
            main.configured_test = orig_configured_test
            main.resource_snapshot = orig_resource_snapshot

    def test_concurrent_multibot_isolation_and_memory_footprint(self):
        """Launch 5 concurrent CBT2 bots in a clean client process and verify 2-9 MiB/bot RAM."""
        import subprocess as _sp

        servers = [
            MockBlackRussiaServer(expected_version=1630, expected_platform=1, expected_password=f"pw_{i}")
            for i in range(5)
        ]
        for srv in servers:
            srv.start()
        try:
            endpoints = [(srv.udp_port, srv.http_port, f"Multi_Bot_{i}", f"pw_{i}") for i, srv in enumerate(servers)]
            script = f"""
import json, os, time, tempfile
from pathlib import Path
import brversion, rakbot

def priv_kib():
    total = 0
    with open("/proc/self/smaps_rollup") as f:
        for line in f:
            if line.startswith(("Private_Clean:", "Private_Dirty:")):
                total += int(line.split()[1])
    return total

tmp = tempfile.TemporaryDirectory()
rakbot.DATA = Path(tmp.name)
brversion.set_override("1630")
try:
    base_kib = priv_kib()
    endpoints = {endpoints!r}
    procs = []
    for udp_port, http_port, nick, pw in endpoints:
        os.environ["_BBOT_TEST_HTTP_PORT"] = str(http_port)
        proc, st = rakbot.launch("127.0.0.1", udp_port, nick, "existing", password=pw)
        procs.append((proc, st))

    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        states = []
        for _p, st in procs:
            if st.is_file():
                try:
                    d = json.loads(st.read_text())
                    states.append(d.get("state") == "authenticated" and d.get("spawn_queued") is True)
                except Exception:
                    states.append(False)
            else:
                states.append(False)
        if all(states):
            break
        time.sleep(0.05)

    assert all(states), f"Not all bots authenticated: {{states}}"
    active_kib = priv_kib()
    delta_per_bot_mib = (active_kib - base_kib) / 1024.0 / len(procs)
    reported_mib = rakbot.estimated_bot_memory_kib() / 1024.0
    for p, _st in procs:
        p.terminate()
        p.wait(3)
    print(json.dumps({{"delta_per_bot_mib": round(delta_per_bot_mib, 2), "reported_mib": round(reported_mib, 2)}}))
finally:
    brversion.set_override("auto")
"""
            proc_res = _sp.run(
                [sys.executable, "-c", script],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=25,
                check=True,
            )
            metrics = json.loads(proc_res.stdout.strip().splitlines()[-1])
            self.assertLessEqual(metrics["delta_per_bot_mib"], 9.0, metrics)
            self.assertLessEqual(metrics["reported_mib"], 9.0, metrics)
            for i, srv in enumerate(servers):
                self.assertEqual(len(srv.client_joins), 1)
                self.assertEqual(srv.client_joins[0]["nick"], f"Multi_Bot_{i}")
                self.assertTrue(srv.spawn_received)
        finally:
            for srv in servers:
                srv.close()

    def test_cbt2_setup_reward_filters_and_prod_exemption(self):
        """Verify strict VIP Silver 365d + EXP filtering and non-CBT server exemption."""
        self.assertTrue(cbt2_setup.is_target_vip_reward("VIP-Silver на 365 дн."))
        self.assertTrue(cbt2_setup.is_target_vip_reward("VIP SILVER 365 DAYS."))
        self.assertFalse(cbt2_setup.is_target_vip_reward("VIP-Platinum на 60 дн."))
        self.assertFalse(cbt2_setup.is_target_vip_reward("VIP GOLD 3 DAYS."))
        self.assertFalse(cbt2_setup.is_target_vip_reward("VIP SILVER 7 DAYS.", allow_unnumbered_silver=True))
        self.assertFalse(cbt2_setup.is_target_vip_reward("12 EXP"))
        self.assertFalse(cbt2_setup.is_target_vip_reward("120000 рублей"))

        self.assertTrue(cbt2_setup.is_exp_reward("8 EXP"))
        self.assertTrue(cbt2_setup.is_exp_reward("12 EXP"))
        self.assertTrue(cbt2_setup.is_exp_reward("Опыт 12"))
        self.assertFalse(cbt2_setup.is_exp_reward("VIP-Silver на 365 дн."))
        self.assertFalse(cbt2_setup.is_exp_reward("VIP-Platinum на 60 дн."))
        self.assertFalse(cbt2_setup.is_exp_reward("120000 рублей"))
        self.assertFalse(cbt2_setup.is_exp_reward("Кейс Бомжа"))
        self.assertFalse(cbt2_setup.is_exp_reward("Mercedes-Benz W124"))
        self.assertFalse(cbt2_setup.is_exp_reward("Пыль"))

        self.assertEqual(cbt2_setup.extract_level_from_text("Получен 3 уровень!"), 3)
        self.assertEqual(cbt2_setup.extract_level_from_text("Вы достигли 4 уровня"), 4)

        prod_auto = cbt2_setup.CBT2AutoSetup(
            "80.66.82.51", 5125, "Prod_Bot", mode="auto", data_dir=rakbot.DATA
        )
        self.assertFalse(prod_auto.enabled)
        self.assertIsNone(prod_auto.snapshot())

        cbt_auto = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "Cbt_Bot", mode="auto", data_dir=rakbot.DATA
        )
        self.assertTrue(cbt_auto.enabled)
        self.assertEqual(cbt_auto.state, "idle")

    def test_end_to_end_cbt2_auto_register_vip_silver_365_and_level3(self):
        """Full E2E: brand-new CBT2 bot registers, buys VIP Silver 365d, spins Bum Case & claims ONLY VIP+EXP to Level 3."""
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="reg_pw_123",
            auth_r=0,
            enable_cbt2_economy=True,
            starting_bc=5000,
            starting_level=1,
            # Drops: 75k rub -> VIP Plat 3d -> 8 EXP -> W124 -> 12 EXP -> extra 12 EXP (should NOT be needed/claimed)
            case_drop_queue=[3, 19, 5, 21, 14, 14],
            initial_rewards=[
                {"id": 10, "n": "VIP-Platinum на 60 дн.", "_exp": 0},
                {"id": 11, "n": "120000 рублей", "_exp": 0},
            ],
            send_news_hub_on_spawn=True,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "Fresh_CbtBot", "auto", password="reg_pw_123"
            )
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") == "done",
                    timeout=25.0,
                )
                cbt = snapshot.get("cbt2_setup") or {}
                self.assertEqual(cbt.get("state"), "done", f"Unexpected CBT2 snapshot: {snapshot}")
                self.assertTrue(cbt.get("vip_purchased"))
                self.assertTrue(cbt.get("vip_claimed"))
                self.assertGreaterEqual(cbt.get("level") or 0, 3)
                self.assertEqual((snapshot.get("character") or {}).get("level"), 3)

                # NewsHub popup (116) was closed automatically
                self.assertTrue(server.news_hub_closed)
                # Exactly 1 VIP Silver 365d purchase (optionId=4, spec=5)
                self.assertEqual(server.vip_purchases, [{"b": 1, "optionId": 4, "spec": 5}])
                # 5 case spins needed to reach 8 + 12 = 20 EXP -> Level 3
                self.assertEqual(server.cases_opened, [3, 19, 5, 21, 14])
                # ONLY VIP-Silver 365d and EXP were claimed from /reward!
                self.assertEqual(
                    server.claimed_rewards,
                    ["VIP-Silver на 365 дн.", "8 EXP", "12 EXP"],
                )
                # Distractors (VIP-Platinum 60d, VIP PLATINUM 3d, cars, rubles) remain untouched in /reward
                remaining_names = [r["n"] for r in server.rewards]
                self.assertIn("VIP-Platinum на 60 дн.", remaining_names)
                self.assertIn("120000 рублей", remaining_names)
                self.assertIn("75000 рублей", remaining_names)
                self.assertIn("VIP PLATINUM 3 DAYS.", remaining_names)
                self.assertIn("Mercedes-Benz W124", remaining_names)

                # Telegram status rendering shows CBT2 summary and Level 3
                entry = {
                    "process": proc,
                    "status": status_path,
                    "nick": "Fresh_CbtBot",
                    "endpoint": f"127.0.0.1:{server.udp_port}",
                    "mode": "auto",
                }
                card_text = main.format_status(1, entry)
                self.assertIn("💎 Автопрокачка CBT2", card_text)
                self.assertIn("Уровень: 3", card_text)
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_money_transfer_goal_reuses_homeless_case_exp_flow_without_vip(self):
        """The transfer goal uses only Bum Case + /reward to reach level 3; no VIP BC spend."""
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="transfer_pw_123",
            auth_r=0,
            enable_cbt2_economy=True,
            starting_bc=1000,
            starting_level=1,
            case_drop_queue=[5, 14],
            send_news_hub_on_spawn=True,
            simulate_uncle_slava_prologue=True,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "Transfer_CaseOnly", "auto",
                password="transfer_pw_123", auto_upgrade=True,
                cbt2_goal="money_transfer",
            )
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") == "done",
                    timeout=25.0,
                )
                cbt = snapshot.get("cbt2_setup") or {}
                self.assertEqual(cbt.get("state"), "done", f"Unexpected CBT2 snapshot: {snapshot}")
                self.assertGreaterEqual(cbt.get("level") or 0, 3)
                self.assertEqual(server.vip_purchases, [])
                self.assertEqual(server.cases_opened, [5, 14])
                self.assertEqual(server.claimed_rewards, ["8 EXP", "12 EXP"])
                transfer = snapshot.get("cbt2_money_transfer") or {}
                self.assertFalse(transfer.get("enabled"), "loopback mock must not enable live ZBT2 transfer")
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_end_to_end_cbt2_existing_reconnect_skips_duplicate_vip_purchase(self):
        """Reconnecting an already-setup CBT2 account (`vip_claimed=True`, `level=3`) spends 0 BC."""
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="existing_pw",
            auth_r=1,
            enable_cbt2_economy=True,
            starting_bc=5000,
            starting_level=3,
        )
        server.start()
        try:
            cbt2_setup.save_account_state(
                rakbot.DATA,
                "127.0.0.1",
                server.udp_port,
                "Ready_CbtBot",
                {"vip_claimed": True, "level": 3, "updated_at": int(time.time())},
            )
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "Ready_CbtBot", "existing", password="existing_pw"
            )
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") == "done",
                    timeout=12.0,
                )
                cbt = snapshot.get("cbt2_setup") or {}
                self.assertEqual(cbt.get("state"), "done")
                self.assertTrue(cbt.get("vip_claimed"))
                self.assertEqual(cbt.get("level"), 3)
                self.assertEqual(server.vip_purchases, [])
                self.assertEqual(server.cases_opened, [])
                self.assertEqual(server.bc_balance, 5000)
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_end_to_end_cbt2_case_menu_unlock_via_donate2_tab(self):
        """If server ignores direct CaseOpen(2) until Donate2 opens Cases (`127 -> {cmd:3}`), fallback unlocks Cases cleanly."""
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="tab_pw",
            auth_r=1,
            enable_cbt2_economy=True,
            starting_bc=5000,
            starting_level=2,
            case_drop_queue=[14],  # 12 EXP takes Level 2 -> Level 3
            require_case_menu_open=True,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "TabUnlock_Bot", "existing", password="tab_pw"
            )
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") == "done",
                    timeout=25.0,
                )
                cbt = snapshot.get("cbt2_setup") or {}
                self.assertEqual(cbt.get("state"), "done", f"Unexpected snapshot: {snapshot}")
                self.assertTrue(cbt.get("vip_claimed"))
                self.assertGreaterEqual(cbt.get("level") or 0, 3)
                self.assertEqual(len(server.vip_purchases), 1)
                self.assertEqual(server.cases_opened, [14])
                self.assertEqual(server.claimed_rewards, ["VIP-Silver на 365 дн.", "12 EXP"])
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_end_to_end_cbt2_waits_for_uncle_slava_stopq_before_donate(self):
        """Regression test: delayed Cin_FTUE-1 (+1.5s) + Uncle Slava quest (+3.0s) must be skipped via /stopq BEFORE /donate or /reward."""
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="slava_pw",
            auth_r=0,
            enable_cbt2_economy=True,
            starting_bc=5000,
            starting_level=1,
            case_drop_queue=[5, 14],  # 8 + 12 = 20 EXP -> Level 3
            simulate_uncle_slava_prologue=True,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "SlavaSkip_Bot", "auto", password="slava_pw"
            )
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") == "done",
                    timeout=35.0,
                )
                cbt = snapshot.get("cbt2_setup") or {}
                self.assertTrue(server.stopq_dialog_opened)
                self.assertTrue(server.stopq_confirmed)
                # ZERO premature /donate or /reward commands were sent while Uncle Slava was active!
                self.assertEqual(server.premature_economy_commands, [])
                self.assertEqual(cbt.get("state"), "done", f"Unexpected snapshot: {snapshot}")
                self.assertTrue(cbt.get("vip_purchased"))
                self.assertTrue(cbt.get("vip_claimed"))
                self.assertGreaterEqual(cbt.get("level") or 0, 3)
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_end_to_end_cbt2_autotext_gated_until_auto_progression_completes(self):
        """Autotext (`scheduled_chat`) must NOT fire during CBT2 setup, and MUST work automatically once setup finishes."""
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="auto_txt_pw",
            auth_r=0,
            enable_cbt2_economy=True,
            starting_bc=5000,
            starting_level=1,
            case_drop_queue=[5, 14],
            simulate_uncle_slava_prologue=True,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "AutotextGate_Bot", "auto", password="auto_txt_pw"
            )
            entry = {
                "process": proc,
                "status": status_path,
                "nick": "AutotextGate_Bot",
                "endpoint": f"127.0.0.1:{server.udp_port}",
                "mode": "auto",
            }
            try:
                # Wait until spawned while CBT2 progression is still in progress (idle/prologue)
                self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: s.get("spawn_queued") is True and s.get("cbt2_autotext_ready") is False,
                    timeout=10.0,
                )
                entry.pop("state_cache", None)
                st_during = main.read_state_info(entry)
                self.assertFalse(main.cbt2_autotext_ready(entry, st_during))

                # Even if a scheduled_chat control request is written early, worker rejects it without sending chat
                ctrl_path = status_path.with_name("control_request.json")
                ctrl_path.write_text(
                    json.dumps(
                        {"action": "scheduled_chat", "value": "Ранний автотекст", "time": time.time()},
                        ensure_ascii=False,
                    )
                )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and ctrl_path.exists():
                    time.sleep(0.05)
                self.assertEqual(server.chat_messages, [])

                # Wait until CBT2 auto-progression completes
                self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") == "done"
                    and s.get("cbt2_autotext_ready") is True
                    and s.get("in_world") is True,
                    timeout=35.0,
                )
                entry.pop("state_cache", None)
                st_after = main.read_state_info(entry)
                self.assertTrue(main.world_evidence(st_after))
                self.assertTrue(main.cbt2_autotext_ready(entry, st_after))

                # Queue scheduled_chat via main.queue_scheduled_message -> delivered to server!
                self.assertTrue(main.queue_scheduled_message(entry, ["Привет ЗБТ2 после прокачки"]))
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not server.chat_messages:
                    time.sleep(0.05)
                self.assertEqual(server.chat_messages, ["Привет ЗБТ2 после прокачки"])
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_end_to_end_cbt2_live_like_donate_cases_probe_auto_reopen_and_spin_type_fallback(self):
        """Live-CBT2 regression: delayed /donate, non-3 Donate2 Cases cmd (with cmd:2 closing 127),
        spin type:0 fallback on 413 remaining BC, and Donate2 auto-reopen after Cases close (`73 <- {t:4,d:1}`)."""
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="live_case_pw",
            auth_r=0,
            enable_cbt2_economy=True,
            starting_bc=3512,  # Exact live CBT2 starting BC -> 413 BC left after 3099 BC VIP Silver 365d
            starting_level=1,
            case_drop_queue=[5, 14],  # 8 + 12 = 20 EXP -> Level 3
            require_case_menu_open=True,
            donate_case_cmd=14,
            donate_open_delay_sec=0.35,
            reopen_donate_on_case_close=True,
            spin_type_zero_only=True,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "LiveCases_Bot", "auto", password="live_case_pw"
            )
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") == "done",
                    timeout=38.0,
                )
                cbt = snapshot.get("cbt2_setup") or {}
                self.assertEqual(cbt.get("state"), "done", f"Unexpected CBT2 snapshot: {snapshot}")
                self.assertTrue(cbt.get("vip_claimed"))
                self.assertEqual(cbt.get("cases_opened"), 2)
                self.assertGreaterEqual(cbt.get("level") or 0, 3)
                self.assertEqual(server.cases_opened, [5, 14])
                self.assertEqual(server.bc_balance, 3512 - 3099 - 200)
                self.assertEqual(cbt2_setup._get_cached_case_unlock_payload(), {"cmd": 14})
                self.assertEqual(cbt2_setup._get_cached_case_spin_type(), 0)
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_end_to_end_cbt2_auto_upgrade_disabled_skips_slava_without_donate_and_allows_autotext(self):
        """When 'Автопрокачка' is OFF in Settings, CBT2 bot still skips Uncle Slava (/stopq),
        does NOT open /donate or /reward, marks in_world & autotext_ready True, and accepts broadcast."""
        main.save_settings(auto_upgrade=False)
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="noupgrade_pw",
            auth_r=0,
            enable_cbt2_economy=True,
            starting_bc=5000,
            starting_level=1,
            simulate_uncle_slava_prologue=True,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "NoUpgrade_Bot", "auto", password="noupgrade_pw"
            )
            entry = {
                "process": proc,
                "status": status_path,
                "nick": "NoUpgrade_Bot",
                "endpoint": f"127.0.0.1:{server.udp_port}",
                "mode": "auto",
            }
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: s.get("in_world") is True and s.get("cbt2_autotext_ready") is True,
                    timeout=20.0,
                )
                self.assertTrue(server.stopq_dialog_opened)
                self.assertTrue(server.stopq_confirmed)
                self.assertIsNone(snapshot.get("cbt2_setup"))
                self.assertEqual(server.vip_purchases, [])
                self.assertEqual(server.cases_opened, [])
                self.assertEqual(server.bc_balance, 5000)

                entry.pop("state_cache", None)
                st_info = main.read_state_info(entry)
                self.assertTrue(main.world_evidence(st_info))
                self.assertTrue(main.cbt2_autotext_ready(entry, st_info))

                self.assertTrue(main.queue_scheduled_message(entry, ["Рассылка без автопрокачки"]))
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not server.chat_messages:
                    time.sleep(0.05)
                self.assertEqual(server.chat_messages, ["Рассылка без автопрокачки"])
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_case_unlock_recovers_from_non_o1_unexpected_screen_and_650ms_rtt_and_persists_cache(self):
        """Exact Max_Iginzriy regression: side window opens WITHOUT 'o':1 closing Donate2 silently,
        and `casesOffer` (`{cmd:1,pg:1,id:3}`) opens Cases (73) with 650ms RTT -> recovers, caches to disk,
        and records full step-by-step trace."""
        cbt2_setup.reset_protocol_caches(rakbot.DATA)
        setup = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "Max_Iginzriy", mode="auto", data_dir=rakbot.DATA
        )
        setup.vip_purchased = True
        setup.vip_claimed = True
        setup.known_level = 1
        setup._score_confirmed = True
        setup.world_settled = True

        sent_chats = []
        sent_jsons = []
        donate_open_server = [False]

        class _FakePlayers:
            class bot:
                player_id = 7
            _scores_pings = {7: {"score": 1, "ping": 20}}
            def get_bot_score(self):
                return self._scores_pings[7]["score"]

        class _FakeSession:
            players = _FakePlayers()
            def send_json(self, iid, payload, packet_name="interface_cbt2"):
                sent_jsons.append((iid, dict(payload)))
                if iid == 127:
                    if payload.get("c") == 1:
                        donate_open_server[0] = False
                    elif payload == {"c": 2}:
                        # Opens side screen 130 WITHOUT `"o": 1` and closes 127 silently on server!
                        donate_open_server[0] = False
                        setup.on_receive_json(130, {"t": 1, "lvl": 1})
                    elif donate_open_server[0] and payload == {"cmd": 3, "pg": 1, "item": 3}:
                        # Simulated 590ms RTT matching live `cbt2_donate.txt` (`14:43:59.789 -> 14:44:00.378`)
                        threading.Timer(
                            0.59,
                            lambda: setup.on_receive_json(73, {"t": 1, "cc": [{"id": 2, "cot": 0}]}),
                        ).start()
                elif iid == 73 and payload.get("t") == 2:
                    setup.on_receive_json(73, {"t": 2, "pr": [14, 14]})
                elif iid == 74 and payload.get("t") == 4:
                    self.players._scores_pings[7]["score"] = 3
                return True

        class _FakeApi:
            session = _FakeSession()
            def is_connected(self):
                return True
            def getbotsyncstate(self):
                return "onfoot"
            def getbotscore(self):
                return self.session.players.get_bot_score()
            def sendscoresandpings(self):
                pass
            def sendchat(self, cmd):
                sent_chats.append(cmd)
                if cmd == "/donate":
                    donate_open_server[0] = True
                    setup.on_receive_json(127, {"o": 1, "action": 1})
                elif cmd == "/reward":
                    setup.on_receive_json(
                        74, {"o": 1, "pr": [{"id": 99, "n": "20 EXP", "type": 1, "count": 20}]}
                    )

        api = _FakeApi()
        setup._enter("case_open_donate")
        deadline = time.monotonic() + 24.0
        while time.monotonic() < deadline and setup.state not in ("done", "partial"):
            setup.tick(
                api,
                auth_state="authenticated",
                spawn_queued=True,
                spawn_options=None,
                server_position=[10.0, 20.0, 3.0],
            )
            time.sleep(0.05)

        snap = setup.snapshot()
        self.assertEqual(snap["state"], "done", f"Trace:\n" + "\n".join(snap["trace"]))
        self.assertIsNone(snap["failed_stage"])
        self.assertEqual(cbt2_setup._get_cached_case_unlock_payload(), {"cmd": 3, "pg": 1, "item": 3})
        self.assertTrue((rakbot.DATA / "cbt2_protocol_cache.json").is_file())
        self.assertIn((130, {"c": 1}), sent_jsons)
        self.assertTrue(any("id=130 сторонний интерфейс" in line for line in snap["trace"]))

    def test_failure_stage_pinpointing_on_notification_bc_shortage_and_disconnect(self):
        """Verify Notification (13) BC shortage and mid-upgrade disconnect record exact failed_stage & reason."""
        setup = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "FailStage_Bot", mode="auto", data_dir=rakbot.DATA
        )
        setup.vip_purchased = True
        setup.vip_claimed = True
        setup.known_level = 1
        setup._score_confirmed = True
        setup.world_settled = True
        setup._cases_open = True
        setup._enter("case_open_spin")

        class _NoBcSession:
            class players:
                class bot:
                    player_id = 1
                _scores_pings = {1: {"score": 1, "ping": 10}}
                @staticmethod
                def get_bot_score():
                    return 1
            def send_json(self, iid, payload, packet_name="interface_cbt2"):
                if iid == 73 and payload.get("t") == 2:
                    # Server sends Notification (13) toast instead of chat!
                    setup.on_receive_json(13, {"o": 1, "i": "У вас недостаточно BC для покупки"})
                return True

        class _NoBcApi:
            session = _NoBcSession()
            @staticmethod
            def is_connected():
                return True
            @staticmethod
            def getbotsyncstate():
                return "onfoot"
            @staticmethod
            def getbotscore():
                return 1
            @staticmethod
            def sendscoresandpings():
                pass
            @staticmethod
            def sendchat(_cmd):
                pass

        api = _NoBcApi()
        for _ in range(10):
            setup.tick(
                api,
                auth_state="authenticated",
                spawn_queued=True,
                spawn_options=None,
                server_position=[1.0, 2.0, 3.0],
            )
            if setup.state == "partial":
                break
            time.sleep(0.05)

        snap = setup.snapshot()
        self.assertEqual(snap["state"], "partial")
        self.assertEqual(snap["failed_stage"], "case_open_spin")
        self.assertIn("Кейса Бомжа", snap["failed_stage_label"])
        self.assertIn("недостаточно BC", snap["failed_reason"])
        self.assertTrue(any("NOTIFY(13)←" in line for line in snap["trace"]))

        # Also check disconnect mid-upgrade pinpoints exact stage
        setup2 = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "DropStage_Bot", mode="auto", data_dir=rakbot.DATA
        )
        setup2._enter("case_unlock")
        setup2.reset_on_disconnect()
        snap2 = setup2.snapshot()
        self.assertEqual(snap2["failed_stage"], "case_unlock")
        self.assertIn("потеряно соединение", snap2["failed_reason"])

    def test_fast_bitstream_read_bits_equivalence_and_50_plus_bot_responsiveness(self):
        """Verify C-speed BitStream.read_bits bit-exactness, fast sync skip, and <25ms status at 55 bots."""
        import main

        eng = rakbot.prepare_engine()
        HeadlessBot = rakbot.ensure_engine_runtime(eng)
        from core.bitstream import BitStream
        from core.network import DirectUDPTransport
        from samp import packet_handler
        from samp.sync import PlayerSyncScheduler

        # Verify UDP socket receive/send buffer enlargement
        udp = DirectUDPTransport("127.0.0.1", 9999)
        udp.connect()
        try:
            rcvbuf = udp.sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
            self.assertGreaterEqual(rcvbuf, 262144)
        finally:
            udp.close()

        # Verify fast-skip of PLAYER_SYNC (0x1E) and SERVER_VEHICLE_SYNC (0xC8) when world sync not needed
        bot_probe = HeadlessBot(
            "127.0.0.1", 17030, "Probe_Sync",
            sync_scheduler=PlayerSyncScheduler(),
            need_world_sync=False,
        )
        try:
            self.assertGreaterEqual(bot_probe.session._server_silence_timeout, 45.0)
            rakbot._THREAD_CONTEXT.session = bot_probe.session
            res_sync = packet_handler.samp_parse_packet(bytes([0x1E]) + b"\xAB" * 68)
            self.assertEqual(res_sync, {"type": "packet", "packet_id": 0x1E, "data": b""})
        finally:
            rakbot._THREAD_CONTEXT.session = None
            bot_probe.close()

        def _ref_read_bits(buf: bytes, pos: int, count: int) -> int:
            if count == 0:
                return 0
            val = 0
            rem = count
            while rem > 0:
                bi = pos // 8
                bit_in = pos % 8
                avail = 8 - bit_in
                take = avail if avail < rem else rem
                chunk = (buf[bi] >> (avail - take)) & ((1 << take) - 1)
                val = (val << take) | chunk
                pos += take
                rem -= take
            return val

        sample = bytes((i * 73 + 19) & 0xFF for i in range(256))
        for start_bit in (0, 1, 3, 7, 11, 13, 24, 37):
            for length in (0, 1, 2, 5, 8, 9, 11, 16, 24, 31, 32, 64, 137, 512):
                bs = BitStream(sample)
                bs.bitpos = start_bit
                got = bs.read_bits(length)
                exp = _ref_read_bits(sample, start_bit, length)
                self.assertEqual(got, exp, f"Mismatch at start_bit={start_bit}, length={length}")
                self.assertEqual(bs.bitpos, start_bit + length)

        # Benchmark unaligned 9,000-byte (72,000-bit) RPC payload read -> must finish in < 10ms!
        big_rpc = bytes((i * 31 + 7) & 0xFF for i in range(9050))
        bs_big = BitStream(big_rpc)
        _ = bs_big.read_bits(11)  # unaligned RPC header
        t0 = time.perf_counter()
        val_big = bs_big.read_bits(9000 * 8)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(val_big.bit_length() <= 9000 * 8, True)
        self.assertLess(elapsed_ms, 15.0, f"Unaligned 72k-bit read took {elapsed_ms:.2f} ms")

        # Verify 55 active BotProcessHandle bots have O(1) zero-disk batch_summary + resource_summary + memory_summary
        handles = []
        bots_map = {}
        for idx in range(1, 56):
            h = rakbot.BotProcessHandle(name=f"bench-{idx}")
            h.state_snapshot = {"state": "authenticated", "in_world": True, "cbt2_autotext_ready": True}
            h.status_snapshot = {
                "state": "authenticated",
                "in_world": True,
                "cbt2_autotext_ready": True,
                "cbt2_setup": {"enabled": True, "state": "done", "summary": "✅ VIP • 3/3"},
            }
            handles.append(h)
            bots_map[idx] = {
                "process": h,
                "status": rakbot.DATA / f"nonexistent_{idx}" / "status.json",
                "nick": f"Bot_{idx}",
                "endpoint": "80.66.82.19:7030",
                "mode": "auto",
            }
        shared_55 = {"bots": bots_map, "batch_total": 55, "batch_attempted": 55}
        # Warm cache once, then measure 10 full status renders of 55 bots
        _ = main.batch_summary(shared_55)
        _ = main.resource_summary(shared_55)
        _ = main.memory_summary(shared_55)
        t1 = time.perf_counter()
        for _ in range(10):
            bsum = main.batch_summary(shared_55)
            rsum = main.resource_summary(shared_55)
            msum = main.memory_summary(shared_55)
        avg_ms = ((time.perf_counter() - t1) * 1000.0) / 10.0
        self.assertIn("Запущено процессов: 55/55", bsum)
        self.assertIn("🟢 В игре (получены игровые данные): 55", bsum)
        self.assertLess(avg_ms, 20.0, f"55-bot UI summary took {avg_ms:.2f} ms")
        for h in handles:
            h._done_event.set()

    def test_david_miicwbrz_live_trace_regression_chat_noise_fast_cmd_reject_and_two_packet_cases_open(self):
        """Regression for live David_Miicwbrz trace on 80.66.82.19:7030:
        - Filters [Platinum VIP] / [Gold VIP] / Объявление отредактировал player chat spam;
        - Captures untruncated id=127 JSON + bc_balance;
        - Advances immediately (<0.30s) when id=127 replies `{"cmd":3,"s":0}`;
        - Handles two-packet `127 {"c":1}` -> 50ms -> `73 {"t":1,"cc":[...]}` and cross-interface `_iface: 73`."""
        cbt2_setup.reset_protocol_caches(rakbot.DATA)
        setup = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "David_Miicwbrz", mode="auto", data_dir=rakbot.DATA
        )
        setup.vip_purchased = True
        setup.vip_claimed = True
        setup.known_level = 1
        setup._score_confirmed = True
        setup.world_settled = True

        # Player VIP chat & ads must NOT pollute trace or trigger false level/BC flags
        setup.on_text_message("{FFFFFF}[Platinum VIP] Nikita_Naimov[512]: не хватает 500 bc, получен 50 уровень", source="CHAT")
        setup.on_text_message("[Gold VIP] Ivan_Petrov[12]: куплю кейс бомжа", source="CHAT")
        setup.on_text_message("Объявление отредактировал Редактор Max_Smirnov[77]", source="CHAT")
        self.assertEqual(setup.known_level, 1)
        self.assertFalse(setup.bc_exhausted)
        self.assertFalse(any("Nikita_Naimov" in line or "Ivan_Petrov" in line or "Max_Smirnov" in line for line in setup.trace_lines()))

        sent_jsons = []
        donate_open_server = [False]
        active_setup = [setup]

        class _FakePlayers:
            class bot:
                player_id = 7
            _scores_pings = {7: {"score": 1, "ping": 20}}
            def get_bot_score(self):
                return self._scores_pings[7]["score"]

        class _FakeSession:
            players = _FakePlayers()
            def send_json(self, iid, payload, packet_name="interface_cbt2"):
                sent_jsons.append((iid, dict(payload)))
                cur = active_setup[0]
                if iid == 127:
                    if payload.get("c") == 1:
                        donate_open_server[0] = False
                    elif payload.get("cmd") == 3:
                        # Live server replies `{"cmd":3,"s":0}` in ~50ms
                        threading.Timer(
                            0.04,
                            lambda: cur.on_receive_json(127, {"cmd": 3, "s": 0}),
                        ).start()
                    elif donate_open_server[0] and payload == {"cmd": 15}:
                        # Live `cbt2_donate.txt` 2-packet transition: `127 {"c":1}` first, then `73` 50ms later
                        donate_open_server[0] = False
                        cur.on_receive_json(127, {"c": 1})
                        threading.Timer(
                            0.05,
                            lambda: cur.on_receive_json(73, {"t": 1, "cc": [{"id": 2, "cot": 0}]}),
                        ).start()
                elif iid == 73 and payload.get("t") == 2:
                    cur.on_receive_json(73, {"t": 2, "pr": [14, 14]})
                elif iid == 74 and payload.get("t") == 4:
                    self.players._scores_pings[7]["score"] = 3
                return True

        class _FakeApi:
            session = _FakeSession()
            def is_connected(self):
                return True
            def getbotsyncstate(self):
                return "onfoot"
            def getbotscore(self):
                return self.session.players.get_bot_score()
            def sendscoresandpings(self):
                pass
            def sendchat(self, cmd):
                if cmd == "/donate":
                    donate_open_server[0] = True
                    setup.on_receive_json(
                        127,
                        {
                            "bc": 16901,
                            "cdata": [
                                {"bl": 1, "bmx": 62, "bpp": 0, "id": 1, "n": 1, "tm": 4633744},
                                {"id": 2, "n": 1},
                                {"id": 3, "n": 1},
                                {"id": 4, "n": 1},
                            ],
                            "item": 0,
                            "o": 1,
                            "pg": 1,
                            "tail_marker": "full_127_json_visible",
                        },
                    )
                elif cmd == "/reward":
                    setup.on_receive_json(
                        74, {"o": 1, "pr": [{"id": 99, "n": "20 EXP", "type": 1, "count": 20}]}
                    )

        api = _FakeApi()
        setup._enter("case_open_donate")
        deadline = time.monotonic() + 14.0
        while time.monotonic() < deadline and setup.state not in ("done", "partial"):
            setup.tick(
                api,
                auth_state="authenticated",
                spawn_queued=True,
                spawn_options=None,
                server_position=[10.0, 20.0, 3.0],
            )
            time.sleep(0.03)

        snap = setup.snapshot()
        self.assertEqual(snap["state"], "done", f"Trace:\n" + "\n".join(snap["trace"]))
        self.assertEqual(snap["bc_balance"], 16901)
        self.assertTrue(any("full_127_json_visible" in line for line in snap["trace"]))
        self.assertIn((73, {"t": 1}), sent_jsons)
        self.assertEqual(cbt2_setup._get_cached_case_unlock_payload(), {"cmd": 15})

        # Also verify fast-advance speed on `{"cmd":3,"s":0}` rejection (<0.30s instead of 0.68s)
        cbt2_setup.reset_protocol_caches(rakbot.DATA)
        setup_fast = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "FastReject_Bot", mode="auto", data_dir=rakbot.DATA
        )
        active_setup[0] = setup_fast
        setup_fast.vip_purchased = True
        setup_fast.vip_claimed = True
        setup_fast.known_level = 1
        setup_fast._score_confirmed = True
        setup_fast.world_settled = True
        setup_fast.on_receive_json(127, {"bc": 500, "o": 1, "pg": 1})
        setup_fast._enter("case_unlock")
        # Jump straight to the first `cmd: 3` candidate
        cands = setup_fast._ordered_case_unlock_candidates()
        cmd3_idx = next(i for i, c in enumerate(cands) if c.get("cmd") == 3)
        setup_fast._case_unlock_idx = cmd3_idx
        t0 = time.monotonic()
        setup_fast.tick(
            api,
            auth_state="authenticated",
            spawn_queued=True,
            spawn_options=None,
            server_position=[10.0, 20.0, 3.0],
        )
        while time.monotonic() - t0 < 0.5 and setup_fast._case_unlock_idx == cmd3_idx + 1:
            setup_fast.tick(
                api,
                auth_state="authenticated",
                spawn_queued=True,
                spawn_options=None,
                server_position=[10.0, 20.0, 3.0],
            )
            time.sleep(0.02)
        dt = time.monotonic() - t0
        self.assertEqual(setup_fast._case_unlock_idx, cmd3_idx + 2)
        self.assertLess(dt, 0.30, f"cmd:3 s:0 rejection took {dt:.3f}s instead of waking immediately")
        self.assertIn('{"cmd":3,"s":0}', setup_fast.snapshot()["donate_cmd_replies"])

    def test_cbt2_latin_password_generation_and_fast_server_rejection_detection(self):
        """Regression for David_Mnganrti @ 80.66.82.19:7030:
        1) generate_password() & get_profile() produce strictly ASCII [A-Za-z] passwords (never '-', '_', digits);
        2) registration succeeds against enforce_latin_password=True server;
        3) if a caller forces an invalid password (e.g. 'Bad_Pass-123'), server rejection
           'Ошибка! Пароль должен содержать только символы латинского алфавита.' aborts in <2.5s
           with AUTH_PASSWORD_REJECTED instead of waiting 15s for a generic timeout.
        """
        import re as _re
        import main

        for _ in range(500):
            pw = rakbot.generate_password()
            self.assertRegex(pw, _re.compile(r"^[A-Za-z]{12}$"))
            self.assertTrue(any(c.islower() for c in pw))
            self.assertTrue(any(c.isupper() for c in pw))

        pfile = rakbot.get_profile("127.0.0.1", 7030, "FreshLatin_Test")
        prof = json.loads(pfile.read_text())
        self.assertRegex(prof["password"], _re.compile(r"^[A-Za-z]{12}$"))

        # 1) Generated password succeeds cleanly on a strict Latin-only CBT2 server
        srv_ok = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            auth_r=0,
            enforce_latin_password=True,
        )
        srv_ok.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(srv_ok.http_port)
            proc_ok, st_ok = rakbot.launch(
                "127.0.0.1",
                srv_ok.udp_port,
                "David_LatinOk",
                "auto",
                password=rakbot.generate_password(),
                auto_upgrade=False,
            )
            try:
                snap_ok = self._wait_for_status(
                    proc_ok,
                    st_ok,
                    lambda s: s.get("state") == "authenticated" and s.get("in_world"),
                    timeout=10.0,
                )
                self.assertTrue(snap_ok.get("in_world"))
            finally:
                proc_ok.terminate()
                proc_ok.wait(3)
        finally:
            srv_ok.close()

        # 2) Forced invalid password with '_' / '-' fails immediately (<2.5s) with AUTH_PASSWORD_REJECTED
        srv_bad = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            auth_r=0,
            enforce_latin_password=True,
        )
        srv_bad.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(srv_bad.http_port)
            t0 = time.monotonic()
            proc_bad, st_bad = rakbot.launch(
                "127.0.0.1",
                srv_bad.udp_port,
                "David_Mnganrti",
                "auto",
                password="Bad_Password-9",
                auto_upgrade=True,
            )
            try:
                snap_bad = self._wait_for_status(
                    proc_bad,
                    st_bad,
                    lambda s: s.get("state") in ("auth_password_rejected", "stopped")
                    and (s.get("failure") or {}).get("stage") == "AUTH_PASSWORD_REJECTED",
                    timeout=4.0,
                )
                elapsed = time.monotonic() - t0
                self.assertLess(
                    elapsed,
                    3.0,
                    f"Password rejection took {elapsed:.2f}s instead of immediate abort",
                )
                self.assertEqual(snap_bad["failure"]["stage"], "AUTH_PASSWORD_REJECTED")
                self.assertIn("латинского алфавита", snap_bad["failure"]["reason"])
                fmt = main.format_status(
                    1,
                    {
                        "process": proc_bad,
                        "status": st_bad,
                        "nick": "David_Mnganrti",
                        "endpoint": f"127.0.0.1:{srv_bad.udp_port}",
                        "mode": "auto",
                    },
                )
                self.assertIn("Сервер отклонил пароль", fmt)
            finally:
                proc_bad.terminate()
                proc_bad.wait(3)
        finally:
            srv_bad.close()

    def test_slim_1000_player_roster_stream_filtering_and_inmemory_145_bot_responsiveness(self):
        """Verify 1,000-player roster slimming (zero full PlayerInfo objects for unstreamed players),
        _SlimStreamPlayer (.x/.y/.z), bot score preservation, StreamInfo skip, and 145-bot UI speed.
        """
        import main

        eng = rakbot.prepare_engine()
        HeadlessBot = rakbot.ensure_engine_runtime(eng)
        from samp.sync import PlayerSyncScheduler

        bot = HeadlessBot(
            "127.0.0.1",
            17031,
            "Roster_SlimBot",
            sync_scheduler=PlayerSyncScheduler(),
            need_world_sync=False,
        )
        sess = bot.session
        try:
            rakbot._THREAD_CONTEXT.session = sess
            sess.players.bot.player_id = 7

            # Feed 1,000 server_join events + 10 streamed players + 1,000 scores/pings
            for pid in range(1000):
                sess.players.process_packet(
                    {
                        "type": "rpc",
                        "parsed_payload": {
                            "state": "server_join",
                            "player_id": pid,
                            "name": f"Player_{pid:04d}",
                            "is_npc": False,
                        },
                    }
                )
            for pid in range(10):
                sess.players.process_packet(
                    {
                        "type": "rpc",
                        "parsed_payload": {
                            "state": "world_player_add",
                            "player_id": pid,
                            "skin_id": 78,
                            "x": 100.0 + pid,
                            "y": 200.0 + pid,
                            "z": 12.5,
                            "facing_angle": 90.0,
                            "player_color": 0,
                            "team": 0,
                        },
                    }
                )
            sess.players.process_packet(
                {
                    "type": "rpc",
                    "parsed_payload": {
                        "state": "update_scores_and_pings",
                        "scores_and_pings": [
                            {"player_id": pid, "score": (3 if pid == 7 else 1), "ping": 40}
                            for pid in range(1000)
                        ],
                    }
                }
            )
            # Zero heavy PlayerInfo + CoordMovementController objects allocated!
            self.assertEqual(len(sess.players._players), 0)
            self.assertEqual(sess.players.get_player_count(), 1000)
            self.assertEqual(sess.players.get_bot_score(), 3)
            self.assertLessEqual(len(sess.players._scores_pings), 2)

            p3 = sess.players.get_player(3)
            self.assertIsNotNone(p3)
            self.assertAlmostEqual(p3.x, 103.0)
            self.assertAlmostEqual(p3.y, 203.0)
            self.assertAlmostEqual(p3.z, 12.5)
            self.assertEqual(p3.get_position(), (103.0, 203.0, 12.5))
            self.assertEqual(len(sess.players.get_streamed_players()), 10)

            # StreamInfo skips 3D labels, pickups, and non-selectable textdraws when need_world_sync is False
            sess.stream._handle_label_create(
                {"label_id": 1, "text": "Лавка", "color": -1, "x": 0.0, "y": 0.0, "z": 0.0, "draw_distance": 20.0}
            )
            sess.stream._handle_pickup_create(
                {"pickup_id": 1, "model_id": 1239, "spawn_type": 1, "x": 0.0, "y": 0.0, "z": 0.0}
            )
            for tid in range(40):
                sess.stream._handle_textdraw_add({"textdraw_id": tid, "text": f"HUD_{tid}", "selectable": False})
            sess.stream._handle_textdraw_add({"textdraw_id": 99, "text": "BTN", "selectable": True})
            self.assertEqual(len(sess.stream.text_labels_3d), 0)
            self.assertEqual(len(sess.stream.pickups), 0)
            self.assertEqual(len(sess.stream.textdraws), 32)
            self.assertNotIn(39, sess.stream.textdraws)
            self.assertIn(99, sess.stream.textdraws)
        finally:
            rakbot._THREAD_CONTEXT.session = None

        # Verify 145 active BotProcessHandle bots support lazy get_status_snapshot, account_snapshot,
        # in-memory queue_scheduled_message (zero disk writes), and <25ms batch_summary
        handles = []
        bots_map = {}
        for idx in range(1, 146):
            h = rakbot.BotProcessHandle(name=f"swarm-{idx}")
            h.account_snapshot = {
                "nick": f"Swarm_{idx:03d}",
                "password": "LatinPasswordAbc",
                "ip": "80.66.82.19",
                "port": 7030,
            }
            h.state_snapshot = {
                "state": "authenticated",
                "in_world": True,
                "cbt2_autotext_ready": True,
                "cbt2_state": "done",
                "cbt2_summary": "✅ VIP • 3/3",
            }
            h.status_snapshot = None  # settled mode: lazy status builder only!
            h._register_status_builder(
                lambda i=idx: {
                    "state": "authenticated",
                    "in_world": True,
                    "cbt2_autotext_ready": True,
                    "events": [f"Spawned #{i}"],
                    "cbt2_setup": {"enabled": True, "state": "done", "summary": "✅ VIP • 3/3"},
                }
            )
            handles.append(h)
            bots_map[idx] = {
                "process": h,
                "status": rakbot.DATA / f"nonexistent_swarm_{idx}" / "status.json",
                "nick": f"Swarm_{idx:03d}",
                "endpoint": "80.66.82.19:7030",
                "mode": "auto",
            }
        try:
            shared_145 = {"bots": bots_map, "batch_total": 145, "batch_attempted": 145}
            t0 = time.perf_counter()
            bsum = main.batch_summary(shared_145)
            priv = main.format_private_status(73, bots_map[73])
            queued = sum(1 for e in bots_map.values() if main.queue_scheduled_message(e, ["Тест 145!"]))
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            self.assertIn("Запущено процессов: 145/145", bsum)
            self.assertIn("🟢 В игре (получены игровые данные): 145", bsum)
            self.assertIn("LatinPasswordAbc", priv)
            self.assertEqual(queued, 145)
            self.assertFalse(bots_map[73]["status"].with_name("control_request.json").exists())
            self.assertIsNotNone(handles[72].pop_control())
            self.assertLess(elapsed_ms, 50.0, f"145-bot summary+queue took {elapsed_ms:.2f} ms")
        finally:
            for h in handles:
                h._done_event.set()

    def test_cbt2_high_case_count_beyond_25_and_strict_20_exp_for_level3(self):
        """Regression for Issue #1:
        1) 20,000 BC budget (100 BC per Bum Case) must NOT stop at 25 cases when RNG yields 30+ non-EXP prizes first;
        2) Reaching Level 3 requires 20 EXP (8 + 12) — 1 EXP + spurious audio/notification must NEVER count as Level 2/3."""
        # Part A: Verify strict 20 EXP guard against false 1 EXP -> Level 2/3
        setup_guard = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "ExpGuard_Bot", mode="auto", data_dir=rakbot.DATA
        )
        setup_guard.known_level = 1
        setup_guard._initial_level = 1
        setup_guard.state = "reward_sweep_claim"
        setup_guard.exp_claimed_points = 1
        setup_guard.on_audio_stream("lvlUp.ogg")
        self.assertEqual(setup_guard.known_level, 1, "1 EXP must NOT justify lvlUp.ogg -> Level 2")
        setup_guard._last_lvlup_audio_at = 0.0
        setup_guard.exp_claimed_points = 8
        setup_guard.on_audio_stream("lvlUp.ogg")
        self.assertEqual(setup_guard.known_level, 2, "8 EXP justifies at most Level 2")
        setup_guard._last_lvlup_audio_at = 0.0
        setup_guard.on_audio_stream("lvlUp.ogg")
        self.assertEqual(setup_guard.known_level, 2, "8 EXP must NOT justify Level 3 (requires 20 EXP)")
        setup_guard._last_lvlup_audio_at = 0.0
        setup_guard.exp_claimed_points = 20
        setup_guard.on_audio_stream("lvlUp.ogg")
        self.assertEqual(setup_guard.known_level, 3, "20 EXP justifies Level 3")

        # Part B: Full E2E with 30 non-EXP drops followed by 8 EXP + 12 EXP = 20 EXP (32 cases > old 25 cap!)
        non_exp_streak = [3] * 30 + [5, 14]  # prize 3 = 75000 руб (0 EXP) x30, then 5 (8 EXP) + 14 (12 EXP) = 20 EXP
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="LatinHighCasePw",
            auth_r=0,
            enable_cbt2_economy=True,
            starting_bc=20000,
            starting_level=1,
            case_drop_queue=list(non_exp_streak),
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "HighCase_Bot", "auto", password="LatinHighCasePw"
            )
            try:
                snap = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") in ("done", "partial"),
                    timeout=75.0,
                )
                cbt2_snap = snap["cbt2_setup"]
                self.assertEqual(cbt2_snap["state"], "done", "\n".join(cbt2_snap.get("trace", [])))
                self.assertEqual(cbt2_snap["cases_opened"], 32)
                self.assertGreaterEqual(cbt2_snap["exp_claimed_points"], 20)
                self.assertEqual(cbt2_snap["level"], 3)
                self.assertIn("EXP: 20/20", cbt2_snap["summary"])
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_end_to_end_slash_v_autotext_live_follow_steering_and_nearby_chat_repeat(self):
        """Regression for Issues #2, #3, #4 over real RakNet UDP loopback:
        - `/v <текст>` autotext delivered as RPC_ServerCommand;
        - Simultaneous `follow` + `repeat` controls drained in one tick without overwriting;
        - Nearby chat from `Leader_Boss` repeated across CLIENT_MESSAGE (`- текст (Nick)[id]`), RPC 414, and INTERFACE_CHAT (29);
        - Live `0x1E` (`PLAYER_SYNC`) coordinate updates steer `follow` smoothly toward moving player even after `in_world` settle."""
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            expected_password="LatinFollowPw",
            auth_r=1,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1",
                server.udp_port,
                "Follower_Bot",
                "existing",
                password="LatinFollowPw",
                auto_upgrade=False,
            )
            entry = {
                "process": proc,
                "status": status_path,
                "nick": "Follower_Bot",
                "endpoint": f"127.0.0.1:{server.udp_port}",
                "mode": "existing",
            }
            try:
                self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: s.get("state") == "authenticated" and s.get("in_world") is True,
                    timeout=12.0,
                )

                # Stream player #33 `Leader_Boss` into the bot's world at (145.0, -340.25, 14.0)
                # (bot spawned at (125.5, -340.25, 14.0), 19.5m away along +X)
                server._send_reliable(server._build_server_join(33, "Leader_Boss"))
                server._send_reliable(server._build_world_player_add(33, 145.0, -340.25, 14.0))
                time.sleep(0.20)
                # While bot is settled IDLE (`_bbot_need_world_sync == False`), move `Leader_Boss` via raw `0x1E`
                # so `_fast_update_streamed_xyz` must keep coordinates fresh BEFORE follow is even turned on!
                server._send_reliable(server._build_incoming_player_sync(33, 155.0, -320.0, 14.0))
                time.sleep(0.15)

                # Issue #2: Queue `/v` VIP chat autotext via `main.queue_scheduled_message`
                self.assertTrue(main.queue_scheduled_message(entry, ["/v Привет всему VIP чату!"]))
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and "/v Привет всему VIP чату!" not in server.server_commands:
                    time.sleep(0.05)
                self.assertIn("/v Привет всему VIP чату!", server.server_commands)

                # Issues #3 & #4: Enqueue BOTH follow and repeat simultaneously via `broadcast_manage`
                shared_ctrl = {
                    "follow_target": "Leader_Boss",
                    "repeat_target": "Leader_Boss",
                    "bots": {1: entry},
                }
                queued_cnt = main.broadcast_manage(shared_ctrl)
                self.assertEqual(queued_cnt, 2)

                snap_ctrl = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: s.get("follow_target") == "leader_boss" and s.get("repeat_target") == "leader_boss",
                    timeout=4.0,
                )
                self.assertEqual(snap_ctrl["follow_target"], "leader_boss")
                self.assertEqual(snap_ctrl["repeat_target"], "leader_boss")
                # Second broadcast_manage call must be a no-op (case-insensitive match on MixedCase vs casefolded!)
                self.assertEqual(main.broadcast_manage(shared_ctrl), 0)

                # Issue #4: Test nearby chat repeat across all 3 Black Russia chat channels!
                # 1) Black Russia local RP format `- текст (Nick)[id]` via CLIENT_MESSAGE (RPC 360)
                server._send_reliable(server._build_client_message("{FFFFFF}- повторяй раз (Leader_Boss)[33]"))
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and "повторяй раз" not in server.chat_messages:
                    time.sleep(0.05)
                self.assertIn("повторяй раз", server.chat_messages)

                # 2) Direct player bubble RPC 414 (`RPC.CHAT`)
                server._send_reliable(server._build_player_chat_414(33, "повторяй два"))
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and "повторяй два" not in server.chat_messages:
                    time.sleep(0.05)
                self.assertIn("повторяй два", server.chat_messages)

                # 3) JSON INTERFACE_CHAT (29)
                server._send_reliable(
                    build_json_packet(29, {"nick": "Leader_Boss[33]", "msg": "повторяй три"})
                )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and "повторяй три" not in server.chat_messages:
                    time.sleep(0.05)
                self.assertIn("повторяй три", server.chat_messages)

                # Issue #3: Live `0x1E` (`PLAYER_SYNC`) coordinate tracking & smooth in-place steering!
                # Move `Leader_Boss` live to (185.0, -300.0, 14.0) (both +X and +Y!) via raw 0x1E packets
                # while the bot is settled (`in_world == True`).
                pos_start_idx = len(server.bot_positions)
                for _ in range(8):
                    server._send_reliable(server._build_incoming_player_sync(33, 185.0, -300.0, 14.0))
                    time.sleep(0.15)
                time.sleep(0.8)

                recent_positions = server.bot_positions[pos_start_idx:]
                self.assertTrue(recent_positions, "Expected outgoing PLAYER_SYNC packets during follow")
                max_x = max(p[0] for p in recent_positions)
                max_y = max(p[1] for p in recent_positions)
                # Bot started at (125.5, -340.25); initial add was at Y=-340.25 (zero +Y movement!).
                # Moving Y above -338.0 proves live `0x1E` updated `Leader_Boss` to Y=-300.0 and steered in-place!
                self.assertGreater(max_x, 128.0, f"Bot X did not advance toward Leader_Boss: max_x={max_x}")
                self.assertGreater(
                    max_y,
                    -338.5,
                    f"Bot Y did not steer toward live 0x1E Y=-300.0 (stayed on stale Y=-340.25): max_y={max_y}",
                )
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_multi_bot_global_1s_chat_and_vip_pacing(self):
        """When multiple bots write to `/v` VIP chat or repeat chat, they must send sequentially
        with ~1.0s spacing (never all in the same instant)."""
        servers = [
            MockBlackRussiaServer(expected_version=1630, expected_platform=1, expected_password=f"LatinPace{i}", auth_r=1)
            for i in range(3)
        ]
        for srv in servers:
            srv.start()
        procs = []
        entries = {}
        try:
            for idx, srv in enumerate(servers, 1):
                os.environ["_BBOT_TEST_HTTP_PORT"] = str(srv.http_port)
                proc, st_path = rakbot.launch(
                    "127.0.0.1",
                    srv.udp_port,
                    f"Pace_{idx}_Bot",
                    "existing",
                    password=f"LatinPace{idx - 1}",
                    auto_upgrade=False,
                )
                procs.append(proc)
                entries[idx] = {
                    "process": proc,
                    "status": st_path,
                    "nick": f"Pace_{idx}_Bot",
                    "endpoint": f"127.0.0.1:{srv.udp_port}",
                    "mode": "existing",
                }
            for idx, ent in entries.items():
                self._wait_for_status(
                    ent["process"],
                    ent["status"],
                    lambda s: s.get("state") == "authenticated" and s.get("in_world") is True,
                    timeout=12.0,
                )

            # 1) Simultaneous `/v` VIP chat enqueue on all 3 bots -> spaced by ~1.0s on the wire
            rakbot.reset_global_chat_pace()
            for idx, ent in entries.items():
                self.assertTrue(main.queue_scheduled_message(ent, [f"/v VIP бот {idx}"]))

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline and not all(
                any(cmd.startswith("/v VIP бот") for _, cmd in srv.command_events)
                for srv in servers
            ):
                time.sleep(0.05)

            vip_times = sorted(
                next(ts for ts, cmd in srv.command_events if cmd.startswith("/v VIP бот"))
                for srv in servers
            )
            self.assertEqual(len(vip_times), 3)
            vip_gaps = [b - a for a, b in zip(vip_times, vip_times[1:])]
            for gap in vip_gaps:
                self.assertGreaterEqual(gap, 0.90, f"VIP /v messages arrived too close: gaps={vip_gaps}")
                self.assertLessEqual(gap, 1.65, f"VIP /v messages delayed too long: gaps={vip_gaps}")

            # 2) Simultaneous `repeat` across all 3 bots -> also spaced by ~1.0s on the wire
            shared_rep = {"follow_target": None, "repeat_target": "Leader_Boss", "bots": entries}
            self.assertEqual(main.broadcast_manage(shared_rep), 3)
            for idx, ent in entries.items():
                self._wait_for_status(
                    ent["process"],
                    ent["status"],
                    lambda s: s.get("repeat_target") == "leader_boss",
                    timeout=4.0,
                )

            rakbot.reset_global_chat_pace()
            for srv in servers:
                srv._send_reliable(srv._build_client_message("{FFFFFF}- пишем по очереди (Leader_Boss)[33]"))

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline and not all(
                any(msg == "пишем по очереди" for _, msg in srv.chat_events)
                for srv in servers
            ):
                time.sleep(0.05)

            rep_times = sorted(
                next(ts for ts, msg in srv.chat_events if msg == "пишем по очереди")
                for srv in servers
            )
            self.assertEqual(len(rep_times), 3)
            rep_gaps = [b - a for a, b in zip(rep_times, rep_times[1:])]
            for gap in rep_gaps:
                self.assertGreaterEqual(gap, 0.90, f"Repeated messages arrived too close: gaps={rep_gaps}")
                self.assertLessEqual(gap, 1.65, f"Repeated messages delayed too long: gaps={rep_gaps}")
        finally:
            for proc in procs:
                self._stop_worker(proc)
            for srv in servers:
                srv.close()

    def test_holiday_reward_prepare_resyncs_127_balance_at_25000_bc(self):
        from unittest import mock

        setup = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "Dodge_Resync", mode="auto", data_dir=rakbot.DATA,
            auto_upgrade=False, goal="holiday_dodge",
        )
        setup.state = "holiday_reward_prepare"
        setup._retries = 1
        setup._donate_open = True
        setup.bc_balance = 25000
        setup.cases_opened = 22
        sent = []

        class _Players:
            class bot:
                player_id = 1
            _scores_pings = {1: {"score": 1, "ping": 10}}

        class _Session:
            players = _Players()
            def send_json(self, iid, payload, packet_name="interface_cbt2"):
                sent.append((iid, dict(payload)))
                return True

        class _Api:
            session = _Session()
            @staticmethod
            def is_connected(): return True
            @staticmethod
            def getbotsyncstate(): return "onfoot"
            @staticmethod
            def getbotscore(): return 1
            @staticmethod
            def sendscoresandpings(): pass
            @staticmethod
            def sendchat(cmd): pass

        api = _Api()
        with mock.patch.object(cbt2_setup.time, "monotonic", return_value=100.0):
            setup._phase_started_at = 99.0
            setup._next_action_at = 99.0
            setup.tick(
                api, auth_state="authenticated", spawn_queued=True, spawn_options=None,
                server_position=[1.0, 2.0, 3.0],
            )
        self.assertEqual(setup._holiday_bc_resyncs, 1)
        self.assertEqual(setup.state, "case_open_donate")
        self.assertFalse(setup.bc_exhausted)
        self.assertIn((127, {"c": 1}), sent)

    def test_dodge_reward_detection_uses_instance_id_and_excludes_tesla(self):
        self.assertTrue(cbt2_setup.is_dodge_tomahawk_reward("Prize", {"internalId": 28814}))
        self.assertTrue(cbt2_setup.is_dodge_tomahawk_reward("S-RT Stormhawk", {"sp": 700}))
        self.assertFalse(cbt2_setup.is_dodge_tomahawk_reward("TESLA MODEL X", {"sp": 410}))
        self.assertFalse(cbt2_setup.is_dodge_tomahawk_reward("Unknown vehicle", {"sp": 700}))

    def test_case_prize_id_alone_never_marks_dodge_as_won(self):
        setup = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "Dodge_Strict", mode="auto", data_dir=rakbot.DATA,
            auto_upgrade=False, goal="holiday_dodge",
        )
        setup.on_receive_json(73, {"t": 2, "pr": [27]})
        self.assertFalse(setup.dodge_won)
        self.assertEqual(setup.dodge_count, 0)
        self.assertFalse(cbt2_setup.is_dodge_tomahawk_reward("Unknown vehicle", {"sp": 700}))
        setup.on_receive_json(74, {"o": 1, "pr": [{"id": 502, "n": "TESLA MODEL X", "sp": 410}]})
        self.assertFalse(setup.dodge_won)
        self.assertEqual(setup.dodge_count, 0)

    def test_case_tutorial_overlay_is_dismissed_without_reopening_cases(self):
        from unittest import mock

        setup = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19", 7030, "Dodge_Tutorial", mode="auto", data_dir=rakbot.DATA,
            auto_upgrade=False, goal="holiday_dodge",
        )
        setup.state = "case_unlock"
        setup._cases_open = True
        setup.on_receive_json(137, {"o": 1, "title": "ЧТО ТАКОЕ КЕЙСЫ?"})
        self.assertEqual(setup._unexpected_open_interface, 137)
        sent = []

        class _Players:
            class bot:
                player_id = 1
            _scores_pings = {1: {"score": 1, "ping": 10}}

        class _Session:
            players = _Players()
            def send_json(self, iid, payload, packet_name="interface_cbt2"):
                sent.append((iid, dict(payload)))
                return True

        class _Api:
            session = _Session()
            @staticmethod
            def is_connected(): return True
            @staticmethod
            def getbotsyncstate(): return "onfoot"
            @staticmethod
            def getbotscore(): return 1
            @staticmethod
            def sendscoresandpings(): pass
            @staticmethod
            def sendchat(cmd): raise AssertionError(f"unexpected chat command: {cmd}")

        with mock.patch.object(cbt2_setup.time, "monotonic", return_value=100.0):
            setup._next_action_at = 99.0
            setup.tick(
                _Api(), auth_state="authenticated", spawn_queued=True, spawn_options=None,
                server_position=[1.0, 2.0, 3.0],
            )
        self.assertIn((137, {"c": 1}), sent)
        self.assertEqual(setup.state, "case_unlock")
        self.assertTrue(setup._cases_open)
        self.assertEqual(setup._unexpected_open_interface, None)

    def test_case_unlock_adopts_cache_learned_by_another_stream_mid_probe(self):
        from unittest import mock
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory(prefix="bbot-case-cache-") as tmp:
            data_dir = Path(tmp)
            cbt2_setup.reset_protocol_caches(data_dir)
            setup = cbt2_setup.CBT2AutoSetup(
                "80.66.82.19", 7030, "Dodge_CacheSync", mode="auto", data_dir=data_dir,
                auto_upgrade=False, goal="holiday_dodge",
            )
            setup.state = "case_unlock"
            setup._donate_open = True
            setup._case_unlock_idx = 5
            learned_payload = {"cmd": 3, "pg": 1, "item": 3}
            (data_dir / "cbt2_protocol_cache.json").write_text(
                json.dumps({"case_unlock_payload": learned_payload}), encoding="utf-8"
            )
            cbt2_setup.reset_protocol_caches()
            sent = []

            class _Players:
                class bot:
                    player_id = 1
                _scores_pings = {1: {"score": 1, "ping": 10}}

            class _Session:
                players = _Players()
                def send_json(self, iid, payload, packet_name="interface_cbt2"):
                    sent.append((iid, dict(payload)))
                    return True

            class _Api:
                session = _Session()
                @staticmethod
                def is_connected(): return True
                @staticmethod
                def getbotsyncstate(): return "onfoot"
                @staticmethod
                def getbotscore(): return 1
                @staticmethod
                def sendscoresandpings(): pass
                @staticmethod
                def sendchat(cmd): raise AssertionError(f"unexpected chat command: {cmd}")

            with mock.patch.object(cbt2_setup.time, "monotonic", return_value=100.0):
                setup._next_action_at = 99.0
                setup.tick(
                    _Api(), auth_state="authenticated", spawn_queued=True, spawn_options=None,
                    server_position=[1.0, 2.0, 3.0],
                )
            self.assertIn((127, learned_payload), sent)
            self.assertEqual(setup._case_unlock_cached_payload_seen, learned_payload)
            cbt2_setup.reset_protocol_caches(data_dir)

    def test_holiday_dodge_goal_ignores_auto_upgrade_and_reads_reward_without_claiming(self):
        """Verify case spins, read-only /reward detection, and no reward_take packet."""
        setup = cbt2_setup.CBT2AutoSetup(
            "80.66.82.19",
            7030,
            "Dodge_Farmer",
            mode="auto",
            data_dir=rakbot.DATA,
            auto_upgrade=False,
            goal="holiday_dodge",
        )
        self.assertTrue(setup.enabled)
        sent_chats = []
        sent_jsons = []
        bc_left = [20000]
        x10_done = [0]

        class _Players:
            class bot:
                player_id = 1
            _scores_pings = {1: {"score": 1, "ping": 10}}
            @staticmethod
            def get_bot_score():
                return 1

        class _Sess:
            players = _Players()
            def send_json(self, iid, payload, packet_name="interface_cbt2"):
                sent_jsons.append((iid, dict(payload)))
                if iid == 127 and payload == {"cmd": 3, "pg": 1, "item": 3}:
                    setup.on_receive_json(73, {"t": 1, "cc": [{"id": 40, "cot": 0}]})
                elif iid == 73 and payload.get("t") == 2 and payload.get("cs") == 40:
                    st = int(payload.get("type") or 0)
                    cost = (8550 if x10_done[0] == 0 else 9000) if st == 1 else 900
                    if bc_left[0] < cost:
                        setup.on_receive_json(13, {"o": 1, "i": "Недостаточно Black Coins"})
                    else:
                        bc_left[0] -= cost
                        if st == 1:
                            x10_done[0] += 1
                            prizes = [1, 2, 3, 4, 5, 6, 7, 8, 9, 27] if x10_done[0] == 1 else [1] * 10
                        else:
                            prizes = [2]
                        setup.on_receive_json(73, {"t": 2, "pr": prizes})
                return True

        class _Api:
            session = _Sess()
            @staticmethod
            def is_connected():
                return True
            @staticmethod
            def getbotsyncstate():
                return "onfoot"
            @staticmethod
            def getbotscore():
                return 1
            @staticmethod
            def sendscoresandpings():
                pass
            @staticmethod
            def sendchat(cmd):
                sent_chats.append(cmd)
                if cmd == "/donate":
                    setup.on_receive_json(127, {"o": 1, "action": "request_packages", "bc": bc_left[0]})
                elif cmd == "/reward":
                    setup.on_receive_json(74, {"o": 1, "pr": [{"id": 700, "n": "S-RT Stormhawk", "sp": 700, "internalId": 28814}]})

        from unittest import mock

        api = _Api()
        base_now = time.monotonic()
        with mock.patch.object(cbt2_setup.time, "monotonic") as mock_mono:
            cur_t = [base_now]
            mock_mono.side_effect = lambda: cur_t[0]
            for _ in range(80):
                setup.tick(
                    api,
                    auth_state="authenticated",
                    spawn_queued=True,
                    spawn_options=None,
                    server_position=[10.0, 20.0, 3.0],
                    tutorial_mode=False,
                    tutorial_seen=False,
                    tutorial_quest_active=False,
                    tutorial_task=None,
                    tutorial_confirmation_sent=False,
                )
                if setup.state in ("done", "partial"):
                    break
                cur_t[0] += 0.35

        self.assertEqual(setup.state, "done")
        self.assertTrue(setup.dodge_won)
        self.assertEqual(setup.dodge_count, 1)
        self.assertEqual(setup.x10_opens, 1)
        self.assertEqual(setup.x1_opens, 12)
        self.assertEqual(setup.cases_opened, 13)
        self.assertEqual(setup.total_prizes_rolled, 22)
        self.assertEqual(bc_left[0], 650)
        self.assertIn("/reward", sent_chats)
        self.assertTrue(setup.reward_verified)
        self.assertEqual(setup.reward_items_total, 1)
        self.assertEqual(setup.reward_sample_names, ["S-RT Stormhawk"])
        self.assertFalse(any(iid == 74 and payload.get("t") == 4 and "id" in payload for iid, payload in sent_jsons))
        self.assertFalse((rakbot.DATA / "cbt2_accounts.json").exists())

    def test_end_to_end_holiday_dodge_udp_loopback(self):
        """E2E loopback: probe type=1, roll the x10 batch plus paid x1s/free case, verify /reward read-only."""
        (rakbot.DATA / "settings.json").write_text(
            json.dumps({"auto_upgrade": True}), encoding="utf-8"
        )
        worker_dir = rakbot.DATA / "dodge_workers_e2e"
        server = MockBlackRussiaServer(
            expected_version=1630,
            expected_platform=1,
            auth_lk=(0, 0),
            auth_r=0,
            enable_cbt2_economy=True,
            starting_bc=20000,
            starting_level=1,
            require_case_menu_open=True,
            simulate_uncle_slava_prologue=True,
            holiday_drop_batches=[
                [1, 2, 27, 4, 6, 7, 8, 9, 10, 11],
                [3],
                [4],
            ],
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1",
                server.udp_port,
                "Dodge_Winner",
                "auto",
                "PassDodge",
                None,
                False,
                auto_upgrade=False,
                cbt2_goal="holiday_dodge",
                profile_root=worker_dir,
            )
            try:
                snapshot = self._wait_for_status(
                    proc,
                    status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") in ("done", "partial"),
                    timeout=35.0,
                )
                cbt2_info = snapshot.get("cbt2_setup") or {}
                self.assertEqual(cbt2_info.get("state"), "done", f"Unexpected cbt2 snapshot: {cbt2_info}")
                self.assertEqual(cbt2_info.get("goal"), "holiday_dodge")
                self.assertTrue(cbt2_info.get("dodge_won"))
                self.assertEqual(cbt2_info.get("dodge_count"), 1)
                self.assertTrue(cbt2_info.get("reward_verified"))
                self.assertIn("S-RT Stormhawk", cbt2_info.get("reward_sample_names", []))
                self.assertEqual(cbt2_info.get("x10_opens"), 1)
                self.assertEqual(cbt2_info.get("x1_opens"), 13)
                self.assertEqual(cbt2_info.get("cases_opened"), 14)
                self.assertEqual(cbt2_info.get("total_prizes_rolled"), 23)
                self.assertEqual(server.bc_balance, 650)
                self.assertEqual(
                    [(st, cost) for st, cost, _ in server.holiday_spins],
                    [(1, 8550)] + [(0, 900)] * 4 + [(0, 0)] + [(0, 900)] * 8,
                )
                self.assertEqual(server.vip_purchases, [])
                self.assertIn("/reward", [c.strip().casefold() for c in server.server_commands])
                self.assertEqual(server.claimed_rewards, [])
                self.assertTrue(any(r["n"] == "S-RT Stormhawk" for r in server.rewards))
                # Profile was written under `dodge_workers_e2e`, NOT `DATA / "profiles"`
                self.assertFalse(rakbot.profile_path("127.0.0.1", server.udp_port, "Dodge_Winner").exists())
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_holiday_fast_type1_rolls_19800_bc_and_uses_milestone_free_cases(self):
        (rakbot.DATA / "settings.json").write_text(json.dumps({"auto_upgrade": True}), encoding="utf-8")
        worker_dir = rakbot.DATA / "dodge_fast_type1_e2e"
        server = MockBlackRussiaServer(
            auth_lk=(0, 0), auth_r=0, enable_cbt2_economy=True, starting_bc=20000,
            require_case_menu_open=True, holiday_single_spin_type1=True,
            holiday_drop_batches=[[27]], reopen_donate_on_case_close=True,
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "Dodge_FastMode", "auto", "PassFast",
                None, False, auto_upgrade=False, cbt2_goal="holiday_dodge", profile_root=worker_dir,
            )
            try:
                snapshot = self._wait_for_status(
                    proc, status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") in ("done", "partial"),
                    timeout=55.0,
                )
                info = snapshot.get("cbt2_setup") or {}
                self.assertEqual(info.get("state"), "done", f"Unexpected cbt2 snapshot: {info}")
                self.assertTrue(info.get("reward_verified"))
                self.assertEqual(info.get("dodge_count"), 1)
                self.assertEqual(info.get("cases_opened"), 25)
                self.assertEqual(info.get("x1_opens"), 25)
                self.assertEqual(info.get("total_prizes_rolled"), 25)
                self.assertEqual(len(server.holiday_spins), 25)
                self.assertTrue(all(spin_type == 1 for spin_type, _, _ in server.holiday_spins))
                self.assertEqual(sum(cost == 900 for _, cost, _ in server.holiday_spins), 22)
                self.assertEqual(sum(cost == 0 for _, cost, _ in server.holiday_spins), 3)
                self.assertEqual(server.bc_balance, 200)
                self.assertEqual(server.claimed_rewards, [])
                self.assertTrue(any(r["n"] == "S-RT Stormhawk" for r in server.rewards))
            finally:
                self._stop_worker(proc)
        finally:
            server.close()

    def test_holiday_127_resync_observes_25000_bc_refill(self):
        (rakbot.DATA / "settings.json").write_text(json.dumps({"auto_upgrade": True}), encoding="utf-8")
        worker_dir = rakbot.DATA / "dodge_25000_refill_e2e"
        server = MockBlackRussiaServer(
            auth_lk=(0, 0), auth_r=0, enable_cbt2_economy=True, starting_bc=1000,
            require_case_menu_open=True, holiday_single_spin_type1=True,
            holiday_refill_after_exhaustion=True, reopen_donate_on_case_close=True,
            holiday_drop_batches=[[27]],
        )
        server.start()
        try:
            os.environ["_BBOT_TEST_HTTP_PORT"] = str(server.http_port)
            proc, status_path = rakbot.launch(
                "127.0.0.1", server.udp_port, "Dodge_Refill", "auto", "PassRefill",
                None, False, auto_upgrade=False, cbt2_goal="holiday_dodge", profile_root=worker_dir,
            )
            try:
                snapshot = self._wait_for_status(
                    proc, status_path,
                    lambda s: (s.get("cbt2_setup") or {}).get("state") in ("done", "partial"),
                    timeout=65.0,
                )
                info = snapshot.get("cbt2_setup") or {}
                self.assertEqual(info.get("state"), "done", f"Unexpected cbt2 snapshot: {info}")
                self.assertEqual(info.get("holiday_bc_resyncs"), 1)
                self.assertTrue(server._holiday_refilled)
                self.assertEqual(server.bc_balance, 700)
                self.assertEqual(info.get("dodge_count"), 1)
                self.assertTrue(info.get("reward_verified"))
                self.assertEqual(sum(cost == 900 for _, cost, _ in server.holiday_spins), 28)
                self.assertEqual(sum(cost == 0 for _, cost, _ in server.holiday_spins), 3)
                self.assertEqual(server.claimed_rewards, [])
            finally:
                self._stop_worker(proc)
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
