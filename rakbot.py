"""Run pinned PyRakBR clients in a lightweight isolated multi-bot runtime."""
import ctypes
import gc
import json
import math
import os
import re
import socket
import secrets
import signal
import string
import struct
import subprocess
import sys
import threading
import time
import weakref
from collections import deque
from threading import Event, Lock, Thread
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile
import brversion
import map_capture
from promo import PromoRun, is_tutorial_confirmation
from autopumping import cbt2_setup, cbt2_transfer
from chatmatch import parse_chat_line, is_repeatable, is_allowed_autotext
from slava.tutorial import Tutorial, normalize, tutorial_scheduler

os.environ.setdefault("MALLOC_ARENA_MAX", "2")

STORY_PASSWORD = "444444"

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".bbot"
REVISION = "2aa048da0219124e1c0c5b4cbb81805c45e28338"
ENGINE = DATA / ("PyRakBR-" + REVISION)

_RUNTIME_LOCK = Lock()
_RUNTIME_READY = False
_HEADLESS_BOT_CLS = None
_THREAD_CONTEXT = threading.local()
_ACTIVE_HANDLES = weakref.WeakSet()
_PRE_ENGINE_PRIVATE_KIB = None
_POST_ENGINE_PRIVATE_KIB = None
_ENGINE_FOOTPRINT_KIB = 2560
_PRIVATE_KIB_CACHE = (0.0, None)
_ESTIMATED_KIB_CACHE = (0.0, 0)
_LAST_MALLOC_TRIM_AT = 0.0
_LIBC = None

GLOBAL_CHAT_PACE_SEC = 1.0
_CHAT_PACE_LOCK = threading.Lock()
_NEXT_GLOBAL_CHAT_AT = 0.0


def reserve_global_chat_slot(min_gap: float = GLOBAL_CHAT_PACE_SEC) -> tuple[float, float]:
    """Reserve the next process-wide chat/VIP send timestamp spaced by `min_gap` seconds."""
    global _NEXT_GLOBAL_CHAT_AT
    with _CHAT_PACE_LOCK:
        now = time.monotonic()
        if min_gap <= 0:
            return now, 0.0
        send_at = now if now >= _NEXT_GLOBAL_CHAT_AT else _NEXT_GLOBAL_CHAT_AT
        _NEXT_GLOBAL_CHAT_AT = send_at + float(min_gap)
        return send_at, max(0.0, send_at - now)


def reset_global_chat_pace() -> None:
    """Reset global chat pacing timestamp (for isolated tests)."""
    global _NEXT_GLOBAL_CHAT_AT
    with _CHAT_PACE_LOCK:
        _NEXT_GLOBAL_CHAT_AT = 0.0


CBT2_INIT_GAME_TIMEOUT = 45.0


def extend_cbt2_init_game_timeout(session, log_fn=None):
    """Allow CBT2 servers extra time to send INIT_GAME after CLIENT_JOIN."""
    if not brversion.is_version_endpoint(session.server_ip, session.server_port):
        return False
    old_timeout = session._handshake_stage_timeout
    old_reason = session._handshake_timeout_reason

    def timeout_for(stage):
        if stage == "init_game":
            return CBT2_INIT_GAME_TIMEOUT
        return old_timeout(stage)

    def reason_for(stage):
        if stage == "init_game":
            return f"no INIT_GAME after CLIENT_JOIN within {CBT2_INIT_GAME_TIMEOUT:.1f}s"
        return old_reason(stage)

    session._handshake_stage_timeout = timeout_for
    session._handshake_timeout_reason = reason_for
    if log_fn is not None:
        log_fn(f"CBT2: увеличено ожидание INIT_GAME после CLIENT_JOIN до {CBT2_INIT_GAME_TIMEOUT:.0f}с")
    return True


try:
    if sys.platform.startswith("linux"):
        _LIBC = ctypes.CDLL("libc.so.6")
        # M_ARENA_MAX = -8 on glibc: cap per-thread arenas so 280+ threads never fragment RSS
        _LIBC.mallopt(-8, 2)
except Exception:
    _LIBC = None


def _malloc_trim(*, min_interval=4.0):
    """Return freed C heap pages to the OS kernel (throttled)."""
    global _LAST_MALLOC_TRIM_AT
    if _LIBC is None:
        return
    now = time.monotonic()
    if now - _LAST_MALLOC_TRIM_AT < min_interval:
        return
    _LAST_MALLOC_TRIM_AT = now
    try:
        _LIBC.malloc_trim(0)
    except Exception:
        pass


_LATIN_UPPER = string.ascii_uppercase
_LATIN_LOWER = string.ascii_lowercase
_LATIN_LETTERS = string.ascii_letters
_COLOR_TAG_RE = re.compile(r"\{[0-9A-Fa-f]{6,8}\}")
_AUTH_PASSWORD_REJECT_MARKERS = (
    "пароль должен содержать",
    "некорректный пароль",
    "недопустимый пароль",
    "длина пароля",
    "неверный пароль",
    "неправильный пароль",
    "ошибка пароля",
)


def generate_password(length: int = 12) -> str:
    """Generate a cryptographically random pure ASCII Latin alphabet password ([A-Za-z]).

    Black Russia / CBT2 registration rejects `-`, `_`, and non-Latin characters with:
    «Ошибка! Пароль должен содержать только символы латинского алфавита.»
    A 12-char mixed-case `[A-Za-z]` string (~68.4 bits entropy) is 100% compliant on all servers.
    """
    n = max(8, min(16, int(length)))
    chars = [secrets.choice(_LATIN_UPPER), secrets.choice(_LATIN_LOWER)]
    chars.extend(secrets.choice(_LATIN_LETTERS) for _ in range(n - 2))
    for i in range(len(chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        chars[i], chars[j] = chars[j], chars[i]
    return "".join(chars)


def detect_auth_password_rejection(text: str) -> str | None:
    """Return cleaned server error text if `text` is a registration/login password rejection."""
    if not text or ":" in text[:28]:
        return None
    stripped = _COLOR_TAG_RE.sub("", str(text)).strip()
    if not stripped:
        return None
    low = stripped.casefold()
    if any(marker in low for marker in _AUTH_PASSWORD_REJECT_MARKERS):
        return stripped[:240]
    return None


def is_client_update_notice(text):
    if not isinstance(text, str):
        return False
    notice = " ".join(_COLOR_TAG_RE.sub("", text).casefold().split()).rstrip("!.")
    return notice == "установите последнюю версию игры, для того чтобы войти"


def _read_self_private_kib(*, force=False):
    """Read current process private memory in KiB from Linux `/proc/self` (TTL-cached)."""
    global _PRIVATE_KIB_CACHE
    now = time.monotonic()
    cached_at, cached_val = _PRIVATE_KIB_CACHE
    if not force and cached_val is not None and now - cached_at < 2.5:
        return cached_val
    result = None
    try:
        total = 0
        found = False
        with open("/proc/self/smaps_rollup", encoding="ascii", errors="ignore") as f:
            for line in f:
                if line.startswith(("Private_Clean:", "Private_Dirty:")):
                    total += int(line.split()[1])
                    found = True
        if found:
            result = total
    except (OSError, ValueError, IndexError):
        pass
    if result is None:
        try:
            with open("/proc/self/status", encoding="ascii", errors="ignore") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        result = int(line.split()[1])
                        break
        except (OSError, ValueError, IndexError):
            pass
    if result is not None:
        _PRIVATE_KIB_CACHE = (now, result)
    return result


def active_inprocess_count():
    with _RUNTIME_LOCK:
        return sum(1 for handle in list(_ACTIVE_HANDLES) if handle.poll() is None)


def estimated_bot_memory_kib():
    """Return actual kernel-backed RAM per active in-process bot in KiB (TTL-cached)."""
    global _ESTIMATED_KIB_CACHE
    now = time.monotonic()
    cached_at, cached_val = _ESTIMATED_KIB_CACHE
    if now - cached_at < 1.5 and cached_val > 0:
        return cached_val
    active = active_inprocess_count()
    if active <= 0:
        _ESTIMATED_KIB_CACHE = (now, 0)
        return 0
    now_kib = _read_self_private_kib()
    if now_kib is None or _POST_ENGINE_PRIVATE_KIB is None:
        val = 3072
    else:
        live_delta = max(0, now_kib - _POST_ENGINE_PRIVATE_KIB)
        total_kib = _ENGINE_FOOTPRINT_KIB + max(active * 256, live_delta)
        floor_kib = 2048 if active == 1 else (384 if active >= 10 else 1024)
        val = max(floor_kib, total_kib // active)
    _ESTIMATED_KIB_CACHE = (now, val)
    return val


class LocalEventEmitter:
    """Lightweight per-bot synchronous event emitter with zero background threads."""

    __slots__ = ("_listeners", "_keyed_listeners", "_shutdown")

    def __init__(self):
        self._listeners = {}
        self._keyed_listeners = {}
        self._shutdown = False

    def on(self, event, key=None, sync=False):
        def decorator(func):
            if self._shutdown:
                return func
            if key is None:
                self._listeners.setdefault(event, []).append(func)
            else:
                self._keyed_listeners.setdefault(event, {}).setdefault(key, []).append(func)
            return func
        return decorator

    def off(self, event, func, key=None):
        target = (self._listeners.get(event) if key is None
                  else self._keyed_listeners.get(event, {}).get(key))
        if target and func in target:
            target.remove(func)

    def has_listeners(self, event, key=None):
        if self._listeners.get(event):
            return True
        keyed = self._keyed_listeners.get(event)
        return bool(keyed if key is None else (keyed and keyed.get(key)))

    def emit(self, event, *args, key=None, **kwargs):
        if self._shutdown:
            return
        generic = self._listeners.get(event)
        if generic:
            for func in tuple(generic):
                try:
                    func(*args, **kwargs)
                except Exception:
                    pass
        if key is not None:
            keyed = self._keyed_listeners.get(event)
            specific = keyed.get(key) if keyed else None
            if specific:
                for func in tuple(specific):
                    try:
                        func(*args, **kwargs)
                    except Exception:
                        pass

    def shutdown(self, wait=False):
        self._shutdown = True
        self._listeners.clear()
        self._keyed_listeners.clear()


class BotProcessHandle:
    """`subprocess.Popen`-compatible handle backed by an isolated 256 KiB bot thread."""

    def __init__(self, name="bbot-worker"):
        self.pid = os.getpid()
        self.returncode = None
        self.state_snapshot = None
        self.status_snapshot = None
        self.account_snapshot = None
        self._name = name
        self._stop_event = Event()
        self._wake_event = Event()
        self._done_event = Event()
        self._lock = Lock()
        self._stop_cb = None
        self._status_builder = None
        self._status_cache = (0.0, None)
        self._control_queue = deque()
        self._spawn_queue = deque()
        self._cancel_scheduled_chat_seq = 0
        self._terminated = False
        self._thread = None

    def _register_stop_callback(self, callback):
        with self._lock:
            self._stop_cb = callback
            already_stopped = self._stop_event.is_set()
        if already_stopped and callback is not None:
            try:
                callback()
            except Exception:
                pass

    def _register_status_builder(self, builder):
        with self._lock:
            if not self._done_event.is_set():
                self._status_builder = builder

    def get_status_snapshot(self):
        if self._done_event.is_set():
            return self.status_snapshot
        with self._lock:
            builder = self._status_builder
            cached_at, cached_val = self._status_cache
        if builder is None:
            return self.status_snapshot
        now = time.monotonic()
        if cached_val is not None and now - cached_at < 0.35:
            return cached_val
        try:
            snap = builder()
        except Exception:
            return self.status_snapshot
        if isinstance(snap, dict):
            with self._lock:
                self._status_cache = (now, snap)
            self.status_snapshot = snap
            return snap
        return self.status_snapshot

    def invalidate_status_cache(self):
        with self._lock:
            self._status_cache = (0.0, None)

    def has_pending_control(self) -> bool:
        with self._lock:
            return bool(self._control_queue)

    def has_manual_control(self, *, ignored=("scheduled_chat",)) -> bool:
        with self._lock:
            return any(item.get("action") not in ignored for item in self._control_queue)

    def enqueue_control(self, job: dict) -> bool:
        action = str(job.get("action") or "")
        with self._lock:
            if self._done_event.is_set():
                return False
            if action in ("follow", "repeat"):
                if self._control_queue:
                    kept = [j for j in self._control_queue if j.get("action") != action]
                    self._control_queue.clear()
                    self._control_queue.extend(kept)
                self._control_queue.append(dict(job))
            else:
                if any(j.get("action") not in ("follow", "repeat") for j in self._control_queue):
                    return False
                self._control_queue.append(dict(job))
        self._wake_event.set()
        return True

    def pop_control(self) -> dict | None:
        with self._lock:
            return self._control_queue.popleft() if self._control_queue else None

    def clear_scheduled_chat(self) -> None:
        with self._lock:
            self._cancel_scheduled_chat_seq += 1
            if self._control_queue:
                kept = [j for j in self._control_queue if j.get("action") != "scheduled_chat"]
                self._control_queue.clear()
                self._control_queue.extend(kept)
        self._wake_event.set()

    def enqueue_spawn(self, spawn_id: int) -> bool:
        with self._lock:
            if self._done_event.is_set():
                return False
            self._spawn_queue.clear()
            self._spawn_queue.append(int(spawn_id))
        self._wake_event.set()
        return True

    def pop_spawn(self) -> int | None:
        with self._lock:
            return self._spawn_queue.popleft() if self._spawn_queue else None

    def wait_loop(self, timeout: float) -> None:
        if self._stop_event.is_set():
            return
        if self._wake_event.wait(timeout=timeout) and not self._stop_event.is_set():
            self._wake_event.clear()

    def _start(self, target):
        def _runner():
            rc = 1
            try:
                res = target()
                rc = 0 if res is None else int(res)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
            except Exception:
                rc = 1
            finally:
                with self._lock:
                    builder = self._status_builder
                    self._status_builder = None
                    self._stop_cb = None
                    self._control_queue.clear()
                    self._spawn_queue.clear()
                    if self._terminated and rc == 0:
                        rc = -15
                    self.returncode = rc
                if builder is not None and self.status_snapshot is None:
                    try:
                        self.status_snapshot = builder()
                    except Exception:
                        pass
                self._done_event.set()
                _THREAD_CONTEXT.log_fn = None
                _THREAD_CONTEXT.pkt_hook = None
                _THREAD_CONTEXT.session = None
                gc.collect(0)
                _malloc_trim()

        self._thread = Thread(target=_runner, name=self._name, daemon=True)
        with _RUNTIME_LOCK:
            _ACTIVE_HANDLES.add(self)
        self._thread.start()
        return self

    def poll(self):
        if self._done_event.is_set():
            return self.returncode
        return None

    def wait(self, timeout=None):
        if not self._done_event.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(cmd=self._name, timeout=timeout)
        if self._thread is not None:
            self._thread.join(timeout=0.05)
        return self.returncode

    def terminate(self):
        with self._lock:
            self._terminated = True
            self._stop_event.set()
            self._wake_event.set()
            cb = self._stop_cb
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def kill(self):
        self.terminate()

    def send_signal(self, sig):
        self.terminate()

    def memory_kib(self):
        if self.poll() is not None:
            return 0
        return estimated_bot_memory_kib()


def _set_session_fps(session, fps: float) -> None:
    val = max(1.0, min(1000.0, float(fps)))
    session.fps = val
    session._network_tick_interval = 1.0 / val


class _SlimStreamPlayer:
    """Compact `__slots__` streamed-player record (~240 B vs ~2.8 KiB `PlayerInfo` + `CoordMovementController`)."""

    __slots__ = (
        "player_id", "name", "_x", "_y", "_z", "skin", "team", "color",
        "health", "armour", "facing_angle", "quat_w", "quat_x", "quat_y", "quat_z",
        "lr", "ud", "keys", "velocity_x", "velocity_y", "velocity_z", "_last_velocity_time",
        "weapon_id", "special_action", "animation_id", "animation_flags",
        "surfing_vehicle_id", "surfing_x", "surfing_y", "surfing_z",
        "current_vehicle_id", "vehicle_id", "current_vehicle_seat_id",
        "sync_state", "score", "ping", "is_npc",
    )

    def __init__(self, player_id: int, name: str):
        self.player_id = int(player_id)
        self.name = sys.intern(str(name or f"Unknown_{player_id}"))
        self._x = 0.0
        self._y = 0.0
        self._z = 0.0
        self.skin = 0
        self.team = 0
        self.color = 0
        self.health = 100.0
        self.armour = 0.0
        self.facing_angle = 0.0
        self.quat_w = 1.0
        self.quat_x = 0.0
        self.quat_y = 0.0
        self.quat_z = 0.0
        self.lr = 0
        self.ud = 0
        self.keys = 0
        self.velocity_x = 0.0
        self.velocity_y = 0.0
        self.velocity_z = 0.0
        self._last_velocity_time = 0.0
        self.weapon_id = 0
        self.special_action = 0
        self.animation_id = 0
        self.animation_flags = 0
        self.surfing_vehicle_id = 0
        self.surfing_x = 0.0
        self.surfing_y = 0.0
        self.surfing_z = 0.0
        self.current_vehicle_id = 0
        self.vehicle_id = 0
        self.current_vehicle_seat_id = 0
        self.sync_state = "onfoot"
        self.score = 0
        self.ping = 0
        self.is_npc = False

    @property
    def x(self):
        return self._x

    @property
    def y(self):
        return self._y

    @property
    def z(self):
        return self._z

    def get_position(self):
        return (self._x, self._y, self._z)

    def update_position(self, x, y, z):
        self._x = float(x or 0.0)
        self._y = float(y or 0.0)
        self._z = float(z or 0.0)

    def set_rotation(self, angle):
        self.facing_angle = float(angle or 0.0)

    def clear_current_vehicle(self):
        self.current_vehicle_id = 0
        self.vehicle_id = 0
        self.current_vehicle_seat_id = 0

    def set_onfoot(self):
        self.sync_state = "onfoot"
        self.clear_current_vehicle()

    def set_vehicle_state(self, vehicle_id, seat_id=0, copy_player_position=False):
        vid = int(vehicle_id or 0)
        sid = int(seat_id or 0)
        self.current_vehicle_id = vid
        self.vehicle_id = vid
        self.current_vehicle_seat_id = sid
        self.sync_state = "vehicle" if sid == 0 else "passenger"

    def apply_animation(self, *args, **kwargs):
        pass

    def clear_animation(self):
        self.animation_id = 0
        self.animation_flags = 0


def ensure_engine_runtime(engine=None):
    """Initialize shared PyRakBR engine once with per-bot isolation and 140+ bot RAM/GIL optimizations."""
    global _RUNTIME_READY, _HEADLESS_BOT_CLS
    global _PRE_ENGINE_PRIVATE_KIB, _POST_ENGINE_PRIVATE_KIB, _ENGINE_FOOTPRINT_KIB
    engine_dir = Path(engine or ENGINE)
    with _RUNTIME_LOCK:
        if _RUNTIME_READY and _HEADLESS_BOT_CLS is not None:
            return _HEADLESS_BOT_CLS
        try:
            threading.stack_size(262144)
        except (ValueError, RuntimeError):
            pass
        _PRE_ENGINE_PRIVATE_KIB = _read_self_private_kib(force=True)
        engine_str = str(engine_dir)
        if engine_str not in sys.path:
            sys.path.insert(0, engine_str)

        import socket as _socket
        import bot as _engine_bot
        from bot import Bot
        from core import logger as _engine_logger
        from core.bitstream import BitStream as _BitStream
        from core.http_ping import HttpPrePing as _HttpPrePing
        from core.network import DirectUDPTransport as _DirectUDPTransport
        from core.protocol import RakNetProtocol as _RakNetProtocol
        from logic import events as _engine_events
        from logic.managers import AllPlayersInfo as _AllPlayersInfo, StreamInfo as _StreamInfo
        from samp import packet_handler as _samp_packet_handler
        from samp.parsers import RPC as _RPC, RPCParser as _RPCParser
        from samp.session import SampSession as _SampSession

        # 1. Compact per-bot RakNet reliable/split caches (~800 KiB/bot -> ~85 KiB/bot: saves ~100 MiB @ 140 bots)
        _RakNetProtocol._RECEIVED_RELIABLE_CACHE_SIZE = 1024
        _RakNetProtocol._COMPLETED_SPLIT_CACHE_SIZE = 256
        _RakNetProtocol._RECV_BUFFER_SOFT_LIMIT = 1024

        # 2. C-speed unaligned BitStream read_bits & write_bits (eliminates O(N^2) Python GIL freezes)
        def _fast_read_bits(self, count: int) -> int:
            if count < 0:
                raise ValueError("count must be >= 0")
            if count == 0:
                return 0
            pos = self.bitpos
            buf = self._buffer
            end_pos = pos + count
            if (count & 7) == 0 and (pos & 7) == 0:
                start = pos >> 3
                end = end_pos >> 3
                if end > len(buf):
                    raise EOFError("No more bits")
                self.bitpos = end_pos
                return int.from_bytes(buf[start:end], "big")
            if end_pos > (len(buf) << 3):
                raise EOFError("No more bits")
            start_byte = pos >> 3
            end_byte = (end_pos + 7) >> 3
            raw = int.from_bytes(buf[start_byte:end_byte], "big")
            rshift = (end_byte << 3) - end_pos
            if rshift:
                raw >>= rshift
            self.bitpos = end_pos
            return raw & ((1 << count) - 1)

        _BitStream.read_bits = _fast_read_bits

        # 3. Right-sized UDP socket buffers (128 KiB recv / 64 KiB send -> 4x lower kernel skbuff footprint)
        _orig_udp_connect = _DirectUDPTransport.connect

        def _buffered_udp_connect(self):
            res = _orig_udp_connect(self)
            sock = getattr(self, "sock", None) or getattr(self, "_sock", None)
            if sock is not None:
                for opt, size in ((_socket.SO_RCVBUF, 131072), (_socket.SO_SNDBUF, 65536)):
                    try:
                        sock.setsockopt(_socket.SOL_SOCKET, opt, size)
                    except OSError:
                        pass
            return res

        _DirectUDPTransport.connect = _buffered_udp_connect

        # 4. Slim 1,000-player roster in AllPlayersInfo: interned names + __slots__ streamed players
        #    (cuts live-server roster from ~3.1 MiB/bot down to ~40 KiB/bot -> saves ~430 MiB @ 140 bots!)
        _orig_players_init = _AllPlayersInfo.__init__
        _orig_players_process = _AllPlayersInfo.process_packet

        def _slim_players_init(self):
            _orig_players_init(self)
            self._names = {}

        def _slim_update_scores_and_pings(self, entries):
            bot_id = int(getattr(self.bot, "player_id", -1))
            sess = getattr(_THREAD_CONTEXT, "session", None)
            keep_all = bool(sess is not None and getattr(sess, "_bbot_need_world_sync", False))
            for entry in entries:
                try:
                    pid = int(entry["player_id"])
                    score = int(entry.get("score", 0))
                    ping = int(entry.get("ping", 0))
                except Exception:
                    continue
                if pid == bot_id:
                    self._scores_pings[pid] = {"score": score, "ping": ping}
                    self.bot.score = score
                    self.bot.ping = ping
                elif keep_all:
                    self._scores_pings[pid] = {"score": score, "ping": ping}
                sp = self._streamed_players.get(pid)
                if sp is not None:
                    sp.score = score
                    sp.ping = ping

        def _slim_players_process(self, packet, stream_info=None):
            if packet.get("type") == "rpc":
                parsed = packet.get("parsed_payload")
                if parsed:
                    st = parsed.get("state")
                    if st == "server_join":
                        pid = parsed.get("player_id")
                        if pid is not None:
                            self._names[int(pid)] = sys.intern(str(parsed.get("name") or ""))
                        return
                    if st == "server_quit":
                        pid = parsed.get("player_id")
                        if pid is not None:
                            ipid = int(pid)
                            self._names.pop(ipid, None)
                            self._streamed_players.pop(ipid, None)
                            self._players.pop(ipid, None)
                            self._scores_pings.pop(ipid, None)
                        return
                    if st == "world_player_add":
                        try:
                            pid = int(parsed.get("player_id", -1))
                        except Exception:
                            return
                        if pid < 0:
                            return
                        sp = self._streamed_players.get(pid)
                        if sp is None:
                            sp = _SlimStreamPlayer(pid, self._names.get(pid) or f"Unknown_{pid}")
                            self._streamed_players[pid] = sp
                        sp.skin = int(parsed.get("skin_id", 0))
                        sp.team = int(parsed.get("team", 0))
                        sp.color = int(parsed.get("player_color", 0))
                        if "health" in parsed:
                            sp.health = float(parsed.get("health", sp.health))
                        if "armour" in parsed:
                            sp.armour = float(parsed.get("armour", sp.armour))
                        sp.update_position(parsed.get("x", 0.0), parsed.get("y", 0.0), parsed.get("z", 0.0))
                        sp.set_rotation(parsed.get("facing_angle", 0.0))
                        return
                    if st in ("world_player_remove", "world_player_death"):
                        try:
                            pid = int(parsed.get("player_id", -1))
                        except Exception:
                            return
                        self._streamed_players.pop(pid, None)
                        return
                    if st == "set_player_skin":
                        pid = parsed.get("player_id")
                        skin = parsed.get("skin")
                        if pid == self.bot.player_id:
                            self.bot.skin = skin
                        sp = self._streamed_players.get(pid)
                        if sp is not None:
                            sp.skin = skin
                        return
                    if st == "set_player_name":
                        pid = parsed.get("player_id")
                        name = sys.intern(str(parsed.get("name") or ""))
                        if pid is not None:
                            ipid = int(pid)
                            self._names[ipid] = name
                            sp = self._streamed_players.get(ipid)
                            if sp is not None:
                                sp.name = name
                        return
                    if st in ("apply_player_animation", "clear_player_animation"):
                        if parsed.get("player_id") != self.bot.player_id:
                            return
                    if st == "update_scores_and_pings":
                        _slim_update_scores_and_pings(self, parsed.get("scores_and_pings") or ())
                        return
            else:
                ptype = packet.get("type")
                if ptype in ("player_sync", "vehicle_sync", "passenger_sync"):
                    try:
                        pid = int(packet.get("player_id", -1))
                    except Exception:
                        return
                    sp = self._streamed_players.get(pid)
                    if sp is not None:
                        if "x" in packet:
                            sp._x = float(packet["x"])
                            sp._y = float(packet["y"])
                            sp._z = float(packet["z"])
                        if "velocity_x" in packet:
                            sp.velocity_x = float(packet["velocity_x"])
                            sp.velocity_y = float(packet["velocity_y"])
                            sp.velocity_z = float(packet["velocity_z"])
                            sp._last_velocity_time = time.monotonic()
                        if ptype == "player_sync":
                            sp.sync_state = "onfoot"
                            sp.current_vehicle_id = 0
                        else:
                            sp.sync_state = "vehicle" if ptype == "vehicle_sync" else "passenger"
                            sp.current_vehicle_id = int(packet.get("vehicle_id", 0))
                        return
            return _orig_players_process(self, packet, stream_info=stream_info)

        def _slim_get_all_players(self):
            if self._names:
                return list(self._names.values())
            return [p.name for p in self._players.values()]

        def _slim_get_player_count(self):
            return len(self._names) or len(self._players)

        def _slim_get_player(self, player_id: int):
            pid = int(player_id)
            if pid == self.bot.player_id:
                return self.bot
            sp = self._streamed_players.get(pid)
            if sp is not None:
                return sp
            if pid in self._players:
                return self._players[pid]
            name = self._names.get(pid)
            return _SlimStreamPlayer(pid, name) if name is not None else None

        _AllPlayersInfo.__init__ = _slim_players_init
        _AllPlayersInfo.process_packet = _slim_players_process
        _AllPlayersInfo.update_scores_and_pings = _slim_update_scores_and_pings
        _AllPlayersInfo.get_all_players = _slim_get_all_players
        _AllPlayersInfo.get_player_count = _slim_get_player_count
        _AllPlayersInfo.get_player = _slim_get_player

        # 5. Slim StreamInfo: skip unused 3D text labels & pickups when world sync is off, cap HUD textdraws
        _orig_label_create = _StreamInfo._handle_label_create
        _orig_pickup_create = _StreamInfo._handle_pickup_create
        _orig_textdraw_add = _StreamInfo._handle_textdraw_add
        _orig_vehicle_add = _StreamInfo._handle_vehicle_add

        def _slim_label_create(self, parsed):
            sess = getattr(_THREAD_CONTEXT, "session", None)
            if sess is not None and not getattr(sess, "_bbot_need_world_sync", True):
                return
            return _orig_label_create(self, parsed)

        def _slim_pickup_create(self, parsed):
            sess = getattr(_THREAD_CONTEXT, "session", None)
            if sess is not None and not getattr(sess, "_bbot_need_world_sync", True):
                api = getattr(sess, "api", None)
                if not getattr(api, "_autopickup_enabled", False):
                    return
            return _orig_pickup_create(self, parsed)

        def _slim_textdraw_add(self, parsed):
            sess = getattr(_THREAD_CONTEXT, "session", None)
            if sess is not None and not getattr(sess, "_bbot_need_world_sync", True):
                if len(self.textdraws) >= 32 and int(parsed.get("textdraw_id", -1)) not in self.textdraws:
                    if not parsed.get("selectable"):
                        return
                    self.textdraws.pop(next(iter(self.textdraws)), None)
            return _orig_textdraw_add(self, parsed)

        def _slim_vehicle_add(self, parsed):
            sess = getattr(_THREAD_CONTEXT, "session", None)
            if sess is not None and not getattr(sess, "_bbot_need_world_sync", True):
                if len(self.vehicles) >= 64 and int(parsed.get("vehicle_id", 0)) not in self.vehicles:
                    bot_vid = int(sess.players.bot.get_current_vehicle_id() or 0)
                    for k in list(self.vehicles):
                        if k != bot_vid:
                            self.vehicles.pop(k, None)
                            break
            return _orig_vehicle_add(self, parsed)

        _StreamInfo._handle_label_create = _slim_label_create
        _StreamInfo._handle_pickup_create = _slim_pickup_create
        _StreamInfo._handle_textdraw_add = _slim_textdraw_add
        _StreamInfo._handle_vehicle_add = _slim_vehicle_add

        # 6. C-speed `struct.Struct("<HiI").iter_unpack` for UPDATE_SCORES_AND_PINGS + raw RPC fast-skip
        _SCORE_PING_ITEM = struct.Struct("<HiI")

        def _fast_scores_and_pings(bs):
            rem_bytes = bs.remaining_bits >> 3
            if rem_bytes < 10:
                return {"scores_and_pings": []}
            count = rem_bytes // 10
            raw = bs.read_bytes(count * 10)
            sess = getattr(_THREAD_CONTEXT, "session", None)
            if sess is not None and not getattr(sess, "_bbot_need_world_sync", True):
                bot_id = int(getattr(sess.players.bot, "player_id", -1))
                if bot_id >= 0:
                    for pid, score, ping in _SCORE_PING_ITEM.iter_unpack(raw):
                        if pid == bot_id:
                            return {"scores_and_pings": [{"player_id": pid, "score": score, "ping": ping}]}
                    return {"scores_and_pings": []}
            return {
                "scores_and_pings": [
                    {"player_id": pid, "score": score, "ping": ping}
                    for pid, score, ping in _SCORE_PING_ITEM.iter_unpack(raw)
                ]
            }

        _RPCParser.update_scores_and_pings = staticmethod(_fast_scores_and_pings)
        if 374 in _samp_packet_handler.RPC_PARSERS if hasattr(_samp_packet_handler, "RPC_PARSERS") else False:
            pass
        from samp.parsers import RPC_PARSERS as _RPC_PARSERS_MAP
        if 374 in _RPC_PARSERS_MAP:
            _RPC_PARSERS_MAP[374] = ("update_scores_and_pings", _RPCParser.update_scores_and_pings)

        _orig_read_rpc = _RPC.read_rpc
        # Cosmetic world spam RPCs skipped in O(1) once settled in-world without tutorial/follow:
        # 306=clear_player_animation, 309=delete_3d_text_label, 345=apply_player_animation,
        # 373=destroy_pickup, 377=create_pickup, 432=create_3d_text_label
        _SETTLED_SKIP_RPC_IDS = frozenset((306, 309, 345, 373, 377, 432))

        def _fast_read_rpc(data: bytes):
            if len(data) >= 2:
                sess = getattr(_THREAD_CONTEXT, "session", None)
                if (
                    sess is not None
                    and getattr(sess, "_bbot_in_world", False)
                    and not getattr(sess, "_bbot_need_world_sync", True)
                ):
                    rpc_id = data[0] | ((data[1] >> 7) << 8)
                    if rpc_id == 414 and getattr(sess, "_bbot_repeat_active", False):
                        return _orig_read_rpc(data)
                    if rpc_id in (377, 432) and getattr(sess, "_bbot_map_capture", False):
                        return _orig_read_rpc(data)
                    if rpc_id in _SETTLED_SKIP_RPC_IDS or rpc_id not in _RPC_PARSERS_MAP:
                        return None
            return _orig_read_rpc(data)

        _RPC.read_rpc = staticmethod(_fast_read_rpc)

        _engine_bot.MAX_NICKNAME_LEN = max(int(_engine_bot.MAX_NICKNAME_LEN), 32)
        _engine_logger.configure(
            info=True, debug=False, packet=False, event=False,
            chat=False, dialog=False, gametext=False,
        )
        _original_info = _engine_logger.info

        def _movement_safe_info(message, *, flush=False):
            return _original_info(message)

        _engine_logger.info = _movement_safe_info
        _engine_logger._ensure_writer = lambda: None

        def _routed_safe_print(message, add_timestamp=True):
            fn = getattr(_THREAD_CONTEXT, "log_fn", None)
            if fn is None:
                return
            sess = getattr(_THREAD_CONTEXT, "session", None)
            settled = bool(sess is not None and getattr(sess, "_bbot_in_world", False))
            try:
                for line in str(message).splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    if settled and (
                        "[RPC PARSE ERROR]" in line
                        or "Player joined:" in line
                        or "Player quit:" in line
                        or "Player streamed" in line
                    ):
                        continue
                    fn(line)
            except Exception:
                pass

        _engine_logger._safe_print = _routed_safe_print

        try:
            _engine_events.emitter._pool.shutdown(wait=False)
        except Exception:
            pass
        _orig_global_emit = _engine_events.emitter.emit

        def _routed_emit(event, *args, key=None, **kwargs):
            if args:
                local_em = getattr(args[0], "_local_emitter", None)
                if local_em is not None:
                    local_em.emit(event, *args, key=key, **kwargs)
                    return
            _orig_global_emit(event, *args, key=key, **kwargs)

        _engine_events.emitter.emit = _routed_emit

        _orig_net_loop = _SampSession._network_loop

        def _wrapped_net_loop(self):
            _THREAD_CONTEXT.session = self
            _THREAD_CONTEXT.log_fn = getattr(self, "_bbot_log_fn", None)
            _THREAD_CONTEXT.pkt_hook = getattr(self, "_bbot_pkt_hook", None)
            try:
                return _orig_net_loop(self)
            finally:
                _THREAD_CONTEXT.log_fn = None
                _THREAD_CONTEXT.pkt_hook = None
                _THREAD_CONTEXT.session = None

        _SampSession._network_loop = _wrapped_net_loop

        _orig_reconnect = _SampSession._run_reconnect

        def _wrapped_reconnect(self, delay):
            _THREAD_CONTEXT.session = self
            _THREAD_CONTEXT.log_fn = getattr(self, "_bbot_log_fn", None)
            _THREAD_CONTEXT.pkt_hook = getattr(self, "_bbot_pkt_hook", None)
            try:
                return _orig_reconnect(self, delay)
            finally:
                _THREAD_CONTEXT.log_fn = None
                _THREAD_CONTEXT.pkt_hook = None
                _THREAD_CONTEXT.session = None

        _SampSession._run_reconnect = _wrapped_reconnect

        _orig_parse = _samp_packet_handler.samp_parse_packet
        _SYNC_FAST_SKIP_IDS = frozenset((0x1E, 0xC8, 0xD3, 0x20, 0x24, 0x26, 0x0C, 0xD0))

        def _fast_update_streamed_xyz(sess, body: bytes) -> None:
            streamed = getattr(getattr(sess, "players", None), "_streamed_players", None)
            if not streamed or len(body) < 18:
                return
            pid = struct.unpack_from("<H", body, 1)[0]
            sp = streamed.get(pid)
            if sp is None:
                return
            pkt_id = body[0]
            try:
                if pkt_id == 0x1E:
                    bs = _BitStream(body[3:])
                    if bs.read_bool():
                        bs.skip_bits(16)
                    if bs.read_bool():
                        bs.skip_bits(16)
                    bs.skip_bits(16)
                    sp._x = bs.read_float()
                    sp._y = bs.read_float()
                    sp._z = bs.read_float()
                elif pkt_id == 0xC8 and len(body) >= 30:
                    bs = _BitStream(body[3:])
                    bs.skip_bits(116)
                    sp._x = bs.read_float()
                    sp._y = bs.read_float()
                    sp._z = bs.read_float()
                elif pkt_id == 0xD3 and len(body) >= 27:
                    sp._x, sp._y, sp._z = struct.unpack_from("<fff", body, 15)
            except Exception:
                pass

        def _routed_parse_packet(body):
            if body and body[0] in _SYNC_FAST_SKIP_IDS:
                sess = getattr(_THREAD_CONTEXT, "session", None)
                if sess is not None and not getattr(sess, "_bbot_need_world_sync", True):
                    if body[0] in (0x1E, 0xC8, 0xD3):
                        _fast_update_streamed_xyz(sess, body)
                    return {"type": "packet", "packet_id": body[0], "data": b""}
            res = _orig_parse(body)
            hook = getattr(_THREAD_CONTEXT, "pkt_hook", None)
            if hook is not None and res:
                try:
                    hook(res)
                except Exception:
                    pass
            return res

        _samp_packet_handler.samp_parse_packet = _routed_parse_packet

        for _meth in ("_request_direct", "_request_via_proxy"):
            _orig_req = getattr(_HttpPrePing, _meth, None)
            if _orig_req is None:
                continue

            def _req_wrap(self, host, request, _orig=_orig_req):
                resp = _orig(self, host, request)
                fn = getattr(_THREAD_CONTEXT, "log_fn", None)
                if fn is not None:
                    try:
                        fn(f"HTTP pre-ping {host}: {bytes(resp)[:120]!r}")
                    except Exception:
                        pass
                return resp

            setattr(_HttpPrePing, _meth, _req_wrap)

        class HeadlessBot(Bot):
            def __init__(self, *args, local_emitter=None, log_fn=None, pkt_hook=None,
                         need_world_sync=False, **kwargs):
                super().__init__(*args, **kwargs)
                if local_emitter is not None:
                    self.api._local_emitter = local_emitter
                    self.session._emit_callback = (
                        lambda event, *a, **kw: local_emitter.emit(event, self.api, *a, **kw)
                    )
                self.session._bbot_log_fn = log_fn
                self.session._bbot_pkt_hook = pkt_hook
                self.session._bbot_need_world_sync = bool(need_world_sync)
                self.session._bbot_in_world = False
                self.session._server_silence_timeout = max(
                    float(getattr(self.session, "_server_silence_timeout", 20.0)), 45.0
                )
                extend_cbt2_init_game_timeout(self.session, log_fn=log_fn)

            def _start_window_title_updater(self):
                pass

            def close(self):
                self._window_title_running = False
                local_em = getattr(getattr(self, "api", None), "_local_emitter", None)
                try:
                    if local_em is not None:
                        local_em.emit("onBotStopping", self.api)
                    self.api.disconnect()
                finally:
                    if local_em is not None:
                        local_em.shutdown(wait=False)
                    if hasattr(self, "session"):
                        self.session._bbot_log_fn = None
                        self.session._bbot_pkt_hook = None
                        self.session._emit_callback = None
                        if hasattr(self.session, "http_pre_ping"):
                            self.session.http_pre_ping._log_fn = None

        _HEADLESS_BOT_CLS = HeadlessBot
        _POST_ENGINE_PRIVATE_KIB = _read_self_private_kib(force=True)
        if _PRE_ENGINE_PRIVATE_KIB is not None and _POST_ENGINE_PRIVATE_KIB is not None:
            _ENGINE_FOOTPRINT_KIB = max(2560, _POST_ENGINE_PRIVATE_KIB - _PRE_ENGINE_PRIVATE_KIB)
        _RUNTIME_READY = True
        return _HEADLESS_BOT_CLS


def read_auto_upgrade_setting() -> bool:
    """Read `auto_upgrade` flag from `DATA / 'settings.json'` (default: True)."""
    path = DATA / "settings.json"
    if not path.is_file():
        return True
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if isinstance(raw, dict) and "auto_upgrade" in raw:
        return bool(raw["auto_upgrade"])
    return True


def prepare_engine():
    if (ENGINE / "bot.py").is_file() and (ENGINE / "server_ips.txt").is_file():
        return ENGINE
    with _RUNTIME_LOCK:
        has_bot = (ENGINE / "bot.py").is_file()
        has_ips = (ENGINE / "server_ips.txt").is_file()
        if has_bot and has_ips:
            return ENGINE
        DATA.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(dir=DATA) as directory:
            temp = Path(directory)
            archive = temp / "source.zip"
            url = f"https://codeload.github.com/Sahiro01/PyRakBR-fork/zip/{REVISION}"
            with urlopen(url, timeout=30) as response:
                archive.write_bytes(response.read(8 * 1024 * 1024 + 1))
            if archive.stat().st_size > 8 * 1024 * 1024:
                raise ValueError("Unexpected archive size")
            if has_bot:
                with ZipFile(archive) as z:
                    for entry in z.infolist():
                        parts = PurePosixPath(entry.filename).parts[1:]
                        if not entry.is_dir() and parts == ("server_ips.txt",):
                            tmp_ips = ENGINE / "server_ips.txt.tmp"
                            tmp_ips.write_bytes(z.read(entry))
                            tmp_ips.replace(ENGINE / "server_ips.txt")
                            break
                return ENGINE
            source = temp / "source"
            with ZipFile(archive) as z:
                for entry in z.infolist():
                    parts = PurePosixPath(entry.filename).parts[1:]
                    if entry.is_dir() or not parts or ".." in parts:
                        continue
                    if parts[0] not in {"core", "logic", "samp", "bot.py", "server_ips.txt", "LICENSE"}:
                        continue
                    target = source.joinpath(*parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(z.read(entry))
            if not (source / "bot.py").is_file():
                raise ValueError("PyRakBR source missing")
            source.rename(ENGINE)
        return ENGINE


def profile_path(ip, port, nick, *, root_dir=None):
    base = Path(root_dir) if root_dir is not None else (DATA / "profiles")
    return base / f"{ip}_{port}_{nick}" / "account.json"


_FIRST_NAMES = (
    "Aleksandr", "Aleksey", "Andrey", "Anton", "Artem", "Bogdan", "Boris", "Vadim",
    "Valentin", "Valeriy", "Vasiliy", "Viktor", "Vitaliy", "Vladimir", "Vladislav",
    "Vyacheslav", "Georgiy", "Gleb", "Grigoriy", "Daniil", "Denis", "Dmitriy",
    "Egor", "Evgeniy", "Ivan", "Igor", "Ilya", "Kirill", "Konstantin", "Lev",
    "Leonid", "Maksim", "Matvey", "Mikhail", "Nikita", "Nikolay", "Oleg", "Pavel",
    "Petr", "Roman", "Ruslan", "Sergey", "Stepan", "Timofey", "Fedor", "Yuriy", "Yaroslav",
    "Sasha", "Misha", "Dima", "Vanya", "Kolya", "Zhenya", "Lesha", "Gosha", "Grisha", "Fedya",
    "Petya", "Tolya",
)
_SURNAMES = (
    "Abramov", "Avdeev", "Alekseev", "Andreev", "Antonov", "Afanasyev", "Baranov",
    "Belov", "Belyaev", "Bogdanov", "Borisov", "Vasilev", "Vinogradov", "Volkov",
    "Voronin", "Vorobev", "Gavrilov", "Gerasimov", "Golubev", "Gorbunov",
    "Gromov", "Davydov", "Danilov", "Demidov", "Denisov", "Dmitriev", "Dorofeev",
    "Egorov", "Ermakov", "Zhukov", "Zaitsev", "Zakharov", "Zimin", "Zorin",
    "Ivanov", "Ignatov", "Ilyin", "Isakov", "Kalinin", "Karpov", "Kiselev",
    "Klimov", "Kozlov", "Kolesnikov", "Komarov", "Korolev", "Kotov", "Krylov",
    "Kudryavtsev", "Kuzmin", "Kuznetsov", "Kulikov", "Lebedev", "Leonov", "Loginov",
    "Makarov", "Markov", "Matveev", "Medvedev", "Melnikov", "Mironov", "Morozov",
    "Nazarov", "Nikitin", "Nikolaev", "Novikov", "Orlov", "Osipov", "Pavlov",
    "Panov", "Petrov", "Popov", "Romanov", "Ryabov", "Savin", "Semenov",
    "Sergeev", "Smirnov", "Sokolov", "Sorokin", "Stepanov", "Suvorov", "Tarasov",
    "Tikhonov", "Tkachev", "Titov", "Fedorov", "Filippov", "Frolov", "Kharitonov",
    "Khromov", "Tsvetkov", "Chernov", "Shestakov", "Shirokov", "Shubin", "Yakovlev",
)
# Less common RP surnames used by the nickname generator.  They sit alongside
# the familiar list so regenerated nicks do not collapse into Ivan_Petrov /
# Ivan_Ivanov-style repeats.
_EXTRA_SURNAMES = (
    "Perevragin", "Regehenov", "Peregudov", "Perevalov", "Perezhogin", "Pereverzin",
    "Regentov", "Regalov", "Reginov", "Rehkov",
)
_STORY_SURNAME_ROOTS = (
    "Al", "Bel", "Bor", "Dar", "Dor", "Gor", "Kar", "Kor", "Lar", "Lis", "Mel", "Mir",
    "Mor", "Nov", "Or", "Rad", "Ros", "Sav", "Ser", "Siv", "Sol", "Tor", "Vel", "Vor",
)
_STORY_SURNAME_LINKS = (
    "aba", "ada", "ala", "ana", "ara", "ava", "eda", "ela", "ena", "era", "eva", "ida",
    "ila", "ina", "ira", "iva", "oba", "oda", "ola", "ona", "ora", "uda", "ula", "una",
)
_STORY_SURNAME_ENDS = ("nov", "mov", "rov", "kov", "lin", "nin", "rin", "tin")


def _surname_pool():
    """All surnames available to the RP nickname generators.

    The pool combines the familiar surnames, the extra uncommon surnames above
    (for example ``Perevragin`` and ``Regehenov``) and the generated
    root+link+ending combinations used for story nicks.  Keeping one pool for
    every generator makes regeneration produce genuinely fresh
    ``Name_Surname`` pairs instead of walking only the short classic list.
    """
    generated = (
        root + link + ending
        for root in _STORY_SURNAME_ROOTS
        for link in _STORY_SURNAME_LINKS
        for ending in _STORY_SURNAME_ENDS
    )
    return tuple(dict.fromkeys((*_SURNAMES, *_EXTRA_SURNAMES, *generated)))


def random_nick(ip, port, used, *, busy=None):
    """Random RP `Name_Surname` free locally; `busy` (players online) are skipped too."""
    online = {str(nick).casefold() for nick in (busy or ()) if nick}
    batch = {str(nick).casefold() for nick in used if nick}
    surnames = _surname_pool()
    surname_count = len(surnames)
    total = len(_FIRST_NAMES) * surname_count
    start = secrets.randbelow(total)
    for ignore_online in (False, True):
        for offset in range(total):
            first, last = divmod((start + offset) % total, surname_count)
            nick = f"{_FIRST_NAMES[first]}_{surnames[last]}"
            key = nick.casefold()
            if key in batch or profile_path(ip, port, nick).exists():
                continue
            if not ignore_online and key in online:
                continue
            return nick
    raise ValueError("Все сочетания имён и фамилий для этого сервера уже заняты")


def random_story_nick(ip, port, used, *, first_name=None):
    """Choose a surname absent from the local profiles and the current batch."""
    excluded = {nick.partition("_")[2].casefold() for nick in used}
    endpoint = f"{ip}_{port}_"
    profiles = DATA / "profiles"
    for folder in profiles.glob(f"{endpoint}*"):
        if (folder / "account.json").is_file():
            saved_nick = folder.name[len(endpoint):]
            excluded.add(saved_nick.partition("_")[2].casefold())
    first = first_name or secrets.choice(_FIRST_NAMES)
    if first not in _FIRST_NAMES:
        raise ValueError("Некорректное имя для автоматического запуска сюжета")
    # Story nicks use only the uncommon/generated part of the pool (the
    # extra surnames plus root+link+ending combinations), never the short
    # classic list that produced Ivan_Petrov/Ivan_Ivanov repeats.
    classic = {surname.casefold() for surname in _SURNAMES}
    surnames = tuple(surname for surname in _surname_pool() if surname.casefold() not in classic)
    start = secrets.randbelow(len(surnames))
    for offset in range(len(surnames)):
        surname = surnames[(start + offset) % len(surnames)]
        if surname.casefold() not in excluded:
            return f"{first}_{surname}"
    raise ValueError("На данном сервере исчерпаны фамилии для автоматического запуска сюжета")


RP_NICK_PATTERN = re.compile(r"[A-Z][a-z]+_[A-Z][a-z]+")
SAMP_QUERY_TIMEOUT = 2.0


def saved_rp_nicks(ip, port):
    """Nicks already registered on this endpoint locally — profiles under `.bbot/profiles/`."""
    endpoint = f"{ip}_{port}_"
    found = set()
    for folder in (DATA / "profiles").glob(f"{endpoint}*"):
        nick = folder.name[len(endpoint):]
        if RP_NICK_PATTERN.fullmatch(nick):
            found.add(nick.casefold())
    return found


def _samp_query_names(packet):
    """Pull «Name_Surname» entries out of a SAMP «q» reply.

    Reply layouts differ between server builds, so the payload is scanned rather than
    parsed strictly: a player entry is an ID, a length byte, the name and a score. Names
    that do not look like `Name_Surname` are ignored, and anything unreadable yields an
    empty set — the caller then falls back to the server's own «ник занят» answer.
    """
    if not packet.startswith(b"SAMP") or len(packet) < 8:
        return set()
    names, index = [], 4
    while index < len(packet) - 5 and len(names) < 600:
        size = packet[index]
        raw = packet[index + 1:index + 1 + size] if 5 <= size <= 32 else b""
        if len(raw) == size:
            try:
                nick = raw.decode("ascii")
            except UnicodeDecodeError:
                nick = ""
            if RP_NICK_PATTERN.fullmatch(nick):
                names.append(nick)
                index += 1 + size + 4  # jump over the score that follows the name
                continue
        index += 1
    return {nick.casefold() for nick in names}


def server_online_nicks(ip, port, timeout=SAMP_QUERY_TIMEOUT):
    """Ask the server who is online right now (SAMP UDP query), so a fresh nick avoids them.

    Returns an empty set when the server does not answer, is behind Anti-DDoS or the reply
    is unreadable — nick collisions are then caught by the registration retry.
    """
    try:
        packed = socket.inet_aton(str(ip))
    except OSError:
        return set()
    request = b"SAMP" + packed + struct.pack("<H", int(port)) + b"q"
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        sock.sendto(request, (str(ip), int(port)))
        return _samp_query_names(sock.recv(65535))
    except OSError:
        return set()
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def random_rp_nick(ip, port, used, *, first_name=None, busy=None):
    """A random free RP nickname `Name_Surname` — real RP names, never a taken one.

    The first name comes from `_FIRST_NAMES`; the surname comes from
    `_surname_pool()` — the classic list plus uncommon and generated surnames
    such as ``Perevragin``/``Regehenov``.  The walk starts at a
    `secrets`-shuffled position, so two batches never try the same order.
    Skipped: nicks of the current batch, profiles saved for this endpoint and
    the online players reported by the server. If the whole pool looks busy
    locally, a random combination is still returned and the caller retries on
    the server's «Ник уже занят».
    """
    if first_name is not None and first_name not in _FIRST_NAMES:
        raise ValueError("Некорректное имя для автоматического RP-ника")
    firsts = (first_name,) if first_name else _FIRST_NAMES
    surnames = _surname_pool()
    batch = {nick.casefold() for nick in used}
    online = {nick.casefold() for nick in (busy or ()) if nick}
    saved = saved_rp_nicks(ip, port)
    taken_surnames = {nick.partition("_")[2].casefold() for nick in saved | batch}
    total = len(firsts) * len(surnames)
    start = secrets.randbelow(total)
    # 1 — strictly free: nobody online, never registered here, even the surname is new;
    # 2 — online players still avoided, a repeated surname is fine;
    # 3 — who is online now is ignored, they log out; a saved profile is never reused.
    for stage in (1, 2, 3):
        for offset in range(total):
            index = (start + offset) % total
            nick = f"{firsts[index // len(surnames)]}_{surnames[index % len(surnames)]}"
            key = nick.casefold()
            if key in batch or key in saved:
                continue
            if stage == 1 and nick.partition("_")[2].casefold() in taken_surnames:
                continue
            if stage <= 2 and key in online:
                continue
            return nick
    raise ValueError("Не удалось подобрать свободный RP-ник: все имена уже заняты")


def get_profile(ip, port, nick, password=None, *, root_dir=None):
    path = profile_path(ip, port, nick, root_dir=root_dir)
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text())
        except (OSError, ValueError):
            existing = {}
    device_seed = existing.get("device_seed")
    if password is not None or not path.exists() or not device_seed:
        if password is None:
            password = existing.get("password") or generate_password()
        if not device_seed:
            device_seed = secrets.token_hex(16)
        tmp = path.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"ip": ip, "port": port, "nick": nick,
                       "password": password, "device_seed": device_seed}, f)
        tmp.replace(path)
    return path



def launch(ip, port, nick, mode, password=None, proxy=None, tutorial=False, tutorial_test=False,
           *, auto_upgrade=None, cbt2_goal="vip_level3", profile_root=None, skip_prologue=True):
    if brversion.is_direct_only_endpoint(ip, port):
        proxy = None
    resolved_auto_upgrade = read_auto_upgrade_setting() if auto_upgrade is None else bool(auto_upgrade)
    resolved_goal = str(cbt2_goal or "vip_level3")
    if mode not in ("auto", "existing"):
        raise ValueError("Unsupported account mode")
    if tutorial and mode == "auto":
        password = STORY_PASSWORD
    engine = prepare_engine()
    profile = get_profile(ip, port, nick, password, root_dir=profile_root)
    status = profile.with_name("status.json")
    status.unlink(missing_ok=True)
    status.with_name("state.json").unlink(missing_ok=True)
    status.with_name("spawn_request.json").unlink(missing_ok=True)
    status.with_name("control_request.json").unlink(missing_ok=True)
    if os.environ.get("BBOT_SUBPROCESS") == "1":
        env = {k: v for k, v in os.environ.items()
               if k not in {"BOT_TOKEN", "BOT_OWNER_ID", "BOT_PROXY", "_BBOT_WORKER_PROXY", "_BBOT_AUTO_UPGRADE", "_BBOT_CBT2_GOAL"}}
        if proxy:
            env["_BBOT_WORKER_PROXY"] = proxy
        if tutorial:
            worker_args = [str(ROOT / "slava_worker.py"), str(profile.resolve()), mode]
        else:
            env["_BBOT_AUTO_UPGRADE"] = "1" if resolved_auto_upgrade else "0"
            env["_BBOT_CBT2_GOAL"] = resolved_goal
            worker_args = [str(Path(__file__).resolve()), str(profile), mode, "skip" if skip_prologue else "promo"]
        process = subprocess.Popen(
            [sys.executable, *worker_args],
            cwd=engine, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return process, status

    ensure_engine_runtime(engine)
    http_port_override = os.environ.get("_BBOT_TEST_HTTP_PORT")
    handle = BotProcessHandle(name=f"bbot-{mode}-{nick}")
    try:
        handle.account_snapshot = json.loads(profile.read_text())
    except (OSError, ValueError):
        handle.account_snapshot = {"nick": nick, "password": password}

    if tutorial:
        from slava_worker import worker as quest_worker

        handle._start(lambda: quest_worker(profile, mode, engine=engine, handle=handle, proxy=proxy))
        return handle, status

    handle._start(lambda: worker(
        profile, mode,
        stop_event=handle._stop_event,
        proxy_override=proxy,
        handle=handle,
        http_port_override=http_port_override,
        auto_upgrade=resolved_auto_upgrade,
        cbt2_goal=resolved_goal,
        skip_prologue=skip_prologue,
    ))
    return handle, status



def worker(profile, mode, tutorial=False, tutorial_test=False, *,
           stop_event=None, proxy_override=None, handle=None, http_port_override=None,
           auto_upgrade=None, cbt2_goal=None, skip_prologue=True):
    tutorial = mode == "auto" and tutorial
    if auto_upgrade is None:
        env_flag = os.environ.pop("_BBOT_AUTO_UPGRADE", None)
        auto_upgrade = (env_flag != "0") if env_flag is not None else read_auto_upgrade_setting()
    else:
        auto_upgrade = bool(auto_upgrade)
    if cbt2_goal is None:
        cbt2_goal = os.environ.pop("_BBOT_CBT2_GOAL", None) or "vip_level3"
    else:
        cbt2_goal = str(cbt2_goal or "vip_level3")
    HeadlessBot = ensure_engine_runtime(ENGINE)
    from logic.json_ui import JsonUIConfig
    from logic.registration import RegistrationConfig
    from samp.constants import PacketID, RPC
    from samp.interfaces import InterfaceID, parse_json_payload
    from samp.parsers import RPC_PARSERS
    from samp.sync import PlayerSyncScheduler

    emitter = LocalEventEmitter()
    account = json.loads(profile.read_text())
    tutorial_test = (tutorial and tutorial_test and os.environ.get("BOT_TUTORIAL_TEST_ENDPOINT")
                     == f"{account['ip']}:{account['port']}")
    proxy = proxy_override if proxy_override is not None else os.environ.pop("_BBOT_WORKER_PROXY", None)
    if brversion.is_direct_only_endpoint(account["ip"], account["port"]):
        proxy = None
    status = profile.with_name("status.json")
    stopping = False
    request = status.with_name("spawn_request.json")
    control_request = status.with_name("control_request.json")
    events = deque(maxlen=12)
    engine_log = deque(maxlen=24)
    lock = threading.RLock()
    spawn_options = None
    spawn_queued = False
    server_position = None
    auth_block = None
    network_failure = None
    last_failure = None
    screen = {}
    buttons = {}
    textdraws = {}
    recent_text = deque(maxlen=20)
    unknown_ui = deque(maxlen=10)
    interface_events = deque(maxlen=24)
    interaction_events = deque(maxlen=60) if tutorial else ()

    unknown_rpcs = {}
    test_timeline = deque(maxlen=512) if tutorial_test else ()
    tutorial_seen = False
    tutorial_quest_active = False
    tutorial_skip_attempted = False
    tutorial_skip_attempts = 0
    tutorial_skip_last_at = 0.0
    tutorial_skip_error = False
    tutorial_confirmation_attempted = False
    tutorial_confirmation_sent = False
    tutorial_task = None
    world_seen = False

    tutorial_trace = deque(maxlen=80) if tutorial else ()
    quest = Tutorial(tutorial_trace.append) if tutorial else None
    npc_keys = set()
    frozen = None
    checkpoint = None
    race_checkpoint = None
    map_icons = {}
    nearby_labels = []
    nearby_pickups = []
    pickup_scan = None
    next_label_scan = 0.0
    inventory = None
    players_view = None
    control_result = None
    promo = PromoRun()
    character = None
    follow_target = None
    follow_active = False
    follow_last_point = None
    follow_last_walk = 0.0
    repeat_target = None
    repeat_seen = {}
    repeat_debug = {"seen": 0, "matched": 0, "sent": 0, "skipped": 0, "last": ""}
    last_kick_reason = None
    auth_opened = False
    fallback_attempted = False

    def clean(value):
        value = str(value or "").replace(account["password"], "[скрыто]")
        if account.get("device_seed"):
            value = value.replace(str(account["device_seed"]), "[скрыто]")
        if proxy:
            value = value.replace(proxy, "[прокси скрыт]")
        return value[:1800]

    def set_screen(key, text, choices=()):
        with lock:
            screen[key] = clean(text)
            buttons[key] = [clean(choice) for choice in choices if choice][:50]

    def strings(value, depth=0):
        if depth > 4:
            return []
        if isinstance(value, str):
            return [clean(value)] if value.strip() else []
        if isinstance(value, dict):
            result = []
            for key, item in list(value.items())[:30]:
                if str(key).lower() not in {"password", "pass", "token", "email", "secret", "auth"}:
                    result.extend(strings(item, depth + 1))
            return result[:20]
        if isinstance(value, list):
            return [text for item in value[:20] for text in strings(item, depth + 1)][:20]
        return []

    cbt2_auto = cbt2_setup.CBT2AutoSetup(
        account["ip"],
        int(account["port"]),
        account["nick"],
        mode=mode,
        data_dir=DATA,
        note_fn=lambda msg: events.append(clean(msg)),
        auto_upgrade=auto_upgrade and not tutorial,
        keep_full_trace=bool(tutorial_test or active_inprocess_count() <= 5),
        goal=cbt2_goal,
    )
    money_transfer = cbt2_transfer.CBT2MoneyTransfer(
        account["ip"], int(account["port"]),
        note_fn=lambda msg: events.append(clean(msg)),
        log_fn=lambda msg: events.append(clean(msg)),
    ) if cbt2_goal == "money_transfer" else None

    def _check_auth_password_rejection(api, raw_text):
        nonlocal auth_block, last_failure
        if world_seen or auth_block is not None:
            return
        sess = getattr(api, "session", None)
        reg = getattr(sess, "registration", None) if sess is not None else None
        if reg is None:
            return
        st = reg.status()
        if st.get("state") not in ("registering", "logging_in") or st.get("pending") not in ("password", "login"):
            return
        reason = detect_auth_password_rejection(raw_text)
        if not reason:
            return
        cleaned_reason = clean(reason)
        with lock:
            if auth_block is None:
                auth_block = "auth_password_rejected"
                last_failure = {
                    "code": "auth_password_rejected",
                    "stage": "AUTH_PASSWORD_REJECTED",
                    "reason": cleaned_reason,
                }
                note("Отказ пароля сервером: " + cleaned_reason)
        try:
            with reg._lock:
                reg.pending = None
                reg._queue.clear()
                reg.state = "error"
        except Exception:
            pass
        if handle is not None:
            handle._wake_event.set()

    paced_chat_queue = deque()
    last_cancel_chat_seq = handle._cancel_scheduled_chat_seq if handle is not None else 0

    def enqueue_or_send_paced_chat(api, text: str, kind: str) -> float:
        send_at, delay = reserve_global_chat_slot(GLOBAL_CHAT_PACE_SEC)
        if delay <= 0.005:
            api.sendchat(text)
            return 0.0
        with lock:
            paced_chat_queue.append((send_at, text, kind))
        if handle is not None:
            handle._wake_event.set()
        return delay

    def flush_paced_chat(api) -> float | None:
        nonlocal last_cancel_chat_seq
        if handle is not None:
            cur_seq = handle._cancel_scheduled_chat_seq
            if cur_seq != last_cancel_chat_seq:
                last_cancel_chat_seq = cur_seq
                with lock:
                    kept = [item for item in paced_chat_queue if item[2] != "scheduled_chat"]
                    paced_chat_queue.clear()
                    paced_chat_queue.extend(kept)
        while True:
            now = time.monotonic()
            with lock:
                if not paced_chat_queue:
                    return None
                head_at, head_text, head_kind = paced_chat_queue[0]
                if head_at > now + 0.005:
                    return max(0.01, head_at - now)
                paced_chat_queue.popleft()
            if head_kind == "repeat" and not repeat_target:
                continue
            try:
                api.sendchat(head_text)
            except Exception:
                pass

    def _try_repeat_author_body(api, author: str, body: str) -> None:
        if not repeat_target or not author:
            return
        if author.strip().casefold() != repeat_target:
            return
        with lock:
            repeat_debug["matched"] += 1
        if not is_repeatable(body):
            with lock:
                repeat_debug["skipped"] += 1
                repeat_debug["last"] = "не повторяю (команда/длина): " + clean(body)[:90]
            return
        key = author.strip().casefold() + "|" + body.strip()
        now = time.monotonic()
        if now - repeat_seen.get(key, 0.0) < 2.0:
            return
        repeat_seen[key] = now
        if len(repeat_seen) > 100:
            repeat_seen.clear()
        try:
            delay = enqueue_or_send_paced_chat(api, body.strip(), "repeat")
        except Exception as exc:
            with lock:
                repeat_debug["last"] = "ошибка отправки: " + type(exc).__name__
            return
        with lock:
            repeat_debug["sent"] += 1
            suffix = f" (через {delay:.1f}с)" if delay > 0.01 else ""
            repeat_debug["last"] = f"повторяю{suffix}: " + clean(body)[:90]

    def _try_repeat_line(api, message: str) -> None:
        if not repeat_target or not message:
            return
        with lock:
            repeat_debug["seen"] += 1
        parsed = parse_chat_line(message)
        if parsed is None:
            with lock:
                repeat_debug["last"] = "не разобрал строку: " + clean(message)[:90]
            return
        author, body = parsed
        _try_repeat_author_body(api, author, body)

    @emitter.on("onShowChat", sync=True)
    def on_chat(api, message):
        promo.on_server_chat(message)
        _check_auth_password_rejection(api, message)
        settled_idle = bool(world_seen and not tutorial and not cbt2_auto.is_active())
        with lock:
            if not world_seen and not auth_opened and is_client_update_notice(message):
                record_failure("client_update_required", "client_join",
                               "Сервер требует обновить версию клиента")

            recent_text.append("Чат: " + clean(message))
            if not settled_idle:
                cbt2_auto.on_text_message(message)
            if money_transfer is not None:
                money_transfer.on_text(message)
        _try_repeat_line(api, message)

    @emitter.on("OnGameText", sync=True)
    def on_game_text(api, style, duration, text):
        if world_seen and not tutorial:
            if money_transfer is not None:
                money_transfer.on_text(text)
            return
        with lock:

            recent_text.append("GameText: " + clean(text))
            if money_transfer is not None:
                money_transfer.on_text(text)

    @emitter.on("onShowDialog", sync=True)
    def on_dialog(api, dialog_id, style, title, info, button1, button2):
        set_screen("Диалог", f"{title or ''}\n{info or ''}", (button1, button2))
        with lock:
            if quest and dialog_id not in (-1, 65535, None):
                quest.dialog(clean(title), clean(info))
            record_test_event("story_dialog", dialog_id=dialog_id, style=style,
                              title=clean(title)[:200], buttons=[clean(button1)[:80], clean(button2)[:80]])

    @emitter.on("OnShowTextDraw", sync=True)
    def on_textdraw(api, textdraw_id, info):
        selectable = bool(info.get("selectable"))
        if not tutorial and not selectable and len(textdraws) >= 16 and textdraw_id not in textdraws:
            return
        with lock:
            if not tutorial and len(textdraws) >= 32 and textdraw_id not in textdraws:
                for k, (_, sel) in list(textdraws.items()):
                    if not sel:
                        textdraws.pop(k, None)
                        break
                else:
                    textdraws.pop(next(iter(textdraws)), None)
            textdraws[textdraw_id] = (clean(info.get("text")), selectable)


    @emitter.on("OnTextDrawSetString", sync=True)
    def on_textdraw_update(api, textdraw_id, text):
        with lock:
            if textdraw_id in textdraws:
                textdraws[textdraw_id] = (clean(text), textdraws[textdraw_id][1])


    @emitter.on("onHideTextDraw", sync=True)
    def on_textdraw_hide(api, textdraw_id):
        with lock:
            textdraws.pop(textdraw_id, None)


    @emitter.on("onNpcDialog", sync=True)
    def on_npc(api, name, text, model, choices):

        labels = [f"{item.get('text') or '(без названия)'} (ID {item.get('key')})"
                  for item in choices if isinstance(item, dict)]
        set_screen("NPC", f"{name}\n{text}", labels)
        with lock:
            npc_keys.clear()
            npc_keys.update(item["key"] for item in choices if isinstance(item, dict) and type(item.get("key")) is int)
            if tutorial:

                record_test_event("story_npc", name=clean(name)[:120], choices=labels[:20])
                tutorial_trace.append(clean("NPC: " + str(name) + " | " + " | ".join(labels))[:400])

    @emitter.on("onDialogNPC", sync=True)
    def on_npc_line(api, duration, text, origin):
        set_screen("Реплика NPC", text)

    @emitter.on("onNotification", sync=True)
    def on_notification(api, text, button, has_button):
        _check_auth_password_rejection(api, text)
        set_screen("Уведомление", text, (button,) if has_button else ())
        with lock:
            cbt2_auto.on_text_message(text)
            if money_transfer is not None:
                money_transfer.on_text(text)

    @emitter.on("onCallNotification", sync=True)
    def on_call_notification(api, header, text, button, notification_type):
        set_screen("Боковое уведомление", f"{header}\n{text}", (button,))
        with lock:
            message = f"{header}\n{text}"
            cbt2_auto.on_text_message(message)
            if money_transfer is not None:
                money_transfer.on_text(message)

    @emitter.on("onPlayAudioStream", sync=True)
    @emitter.on("OnPlayAudioStream", sync=True)
    def on_audio_stream(api, url, *_extra):
        with lock:
            cbt2_auto.on_audio_stream(url)

    @emitter.on("OnFreeze", sync=True)
    def on_freeze(api, value):
        nonlocal frozen
        with lock:
            frozen = bool(value)


    @emitter.on("OnSetCheckpoint", sync=True)
    def on_checkpoint(api, x, y, z, radius):
        nonlocal checkpoint
        with lock:
            checkpoint = [x, y, z, radius]

            if tutorial:
                tutorial_trace.append(f"Checkpoint: {checkpoint}")
                record_test_event("story_checkpoint", position=checkpoint)


    @emitter.on("OnDisableCheckpoint", sync=True)
    def on_checkpoint_off(api):
        nonlocal checkpoint
        with lock:
            checkpoint = None


    @emitter.on("OnSetRaceCheckpoint", sync=True)
    def on_race_checkpoint(api, checkpoint_type, position, next_position, radius):
        nonlocal race_checkpoint
        with lock:
            race_checkpoint = {"type": checkpoint_type, "position": list(position),
                               "next": list(next_position), "radius": radius}

            if tutorial:
                tutorial_trace.append(f"RaceCheckpoint: {race_checkpoint}")
                record_test_event("story_race_checkpoint", checkpoint=race_checkpoint)

    @emitter.on("OnDisableRaceCheckpoint", sync=True)
    def on_race_checkpoint_off(api):
        nonlocal race_checkpoint
        with lock:
            race_checkpoint = None


    @emitter.on("onSetMapIcon", sync=True)
    def on_map_icon(api, icon_id, xyz, marker_type, style):
        with lock:
            marker = {"position": list(xyz), "type": marker_type, "style": style}
            if tutorial and map_icons.get(icon_id) != marker:
                tutorial_trace.append(f"MapIcon {icon_id}: {marker}")

            record_test_event("map_icon_set", icon_id=icon_id, marker=marker)
            map_icons[icon_id] = marker

    @emitter.on("onRemoveMapIcon", sync=True)
    def on_map_icon_off(api, icon_id):
        with lock:
            record_test_event("map_icon_removed", icon_id=icon_id)
            map_icons.pop(icon_id, None)

    @emitter.on("OnOpenInventory", sync=True)
    def on_inventory(api, items, skin):
        nonlocal inventory
        with lock:
            inventory = clean(json.dumps(items, ensure_ascii=False))

    @emitter.on("OnCoordMoveEnd", sync=True)
    def on_move_end(api, movement, state):
        with lock:
            note("Движение завершено: " + clean(state))

    @emitter.on("onQuestTask", sync=True)
    def on_quest(api, text):
        apply_quest(text)

    def apply_quest(text):
        nonlocal tutorial_seen, tutorial_quest_active, tutorial_task
        set_screen("Задание", text)
        with lock:
            task = clean(text)
            if quest and task:
                quest.goal(task)
            tutorial_task = task
            tutorial_quest_active = " ".join(str(text).casefold().split()) == "подойти к дяде славе"
            if tutorial_quest_active:
                tutorial_seen = True
            record_test_event("story_task", goal=task[:140])

    def safe_interface_value(value, depth=0):
        if depth > 12:
            return "[ограничение вложенности]"
        if isinstance(value, dict):
            return {
                str(key).replace(account["password"], "[скрыто]"): (
                    "[скрыто]" if str(key).casefold() in
                    {"password", "pass", "token", "email", "secret", "auth", "authorization", "pwd", "p"}
                    else safe_interface_value(item, depth + 1)
                )
                for key, item in list(value.items())[:100]
            }
        if isinstance(value, list):
            return [safe_interface_value(item, depth + 1) for item in value[:100]]
        if isinstance(value, str):
            return value.replace(account["password"], "[скрыто]")[:1800]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if str(value) == account["password"]:
                return "[скрыто]"
        return value

    def record_test_event(kind, **fields):
        # Called with the worker lock held; no packet bodies or credentials.
        if tutorial_test and tutorial_seen:
            test_timeline.append({"unix_ms": time.time_ns() // 1_000_000,
                                  "event": kind, "task": tutorial_task, **fields})

    if tutorial_test:
        # A menu or prize preview does not prove a credit to the character.
        @emitter.on("CaseMenuOpen", sync=True)
        def on_story_cases(api, cases):
            with lock:

                record_test_event("story_case_menu", count=len(cases))

        @emitter.on("CaseRewardOpen", sync=True)
        def on_story_case_result(api, prize_ids):
            if prize_ids:
                with lock:

                    record_test_event("story_case_result", count=len(prize_ids))

        @emitter.on("onRewardList", sync=True)
        def on_story_reward_list(api, rewards):
            with lock:
                record_test_event("story_reward_list", count=len(rewards))

    @emitter.on("onSendPacket", key=PacketID.USER_INTERFACE_SYNC, sync=True)
    def on_promo_cinematic_skip(api, packet_id, payload):
        if not promo.cinematic_pending or int.from_bytes(payload[:2], "little") != InterfaceID.CINEMATIC:
            return
        parsed = parse_json_payload(payload)
        if parsed and parsed["json"].get("t") == 1:
            promo.on_cinematic_skipped()

    @emitter.on("onSendRPC", sync=True)
    def on_test_send_rpc(api, rpc_id, payload):
        if promo.step == "promo_menu" and rpc_id == RPC.SERVER_COMMAND and payload[4:] == b"/promo":
            promo.promo_rpc_seen = True
        if tutorial_test:
            with lock:
                record_test_event("rpc_sent", rpc_id=rpc_id, bytes=len(payload))

    @emitter.on("onReceiveRPC", sync=True)
    def on_unknown_rpc(api, rpc_id, payload):
        if rpc_id == RPC.REQUEST_SPAWN and len(payload) == 1:
            promo.on_training_spawn_grant(payload[0])
        if rpc_id == 313 and isinstance(payload, (bytes, bytearray)) and b"lvlup" in bytes(payload).lower():
            with lock:
                cbt2_auto.on_audio_stream("lvlUp.ogg")
        if rpc_id == 414 and repeat_target and isinstance(payload, (bytes, bytearray)) and len(payload) >= 4:
            try:
                pid = int.from_bytes(payload[:2], "little")
                mlen = payload[2]
                raw_bytes = bytes(payload[3:3 + mlen])
                try:
                    raw_msg = raw_bytes.decode("utf-8").strip()
                except UnicodeDecodeError:
                    raw_msg = raw_bytes.decode("cp1251", errors="ignore").strip()
                if raw_msg:
                    players = api.session.players
                    author = getattr(players, "_names", {}).get(pid)
                    if not author:
                        pl = players.get_player(pid)
                        author = getattr(pl, "name", None)
                    if author:
                        with lock:
                            repeat_debug["seen"] += 1
                        _try_repeat_author_body(api, author, raw_msg)
                    else:
                        _try_repeat_line(api, raw_msg)
            except Exception:
                pass
        if not tutorial or not isinstance(rpc_id, int):
            return
        with lock:
            quest.rpc(rpc_id, payload)
            size = len(payload)
            record_test_event("rpc_received", rpc_id=rpc_id, bytes=size,
                              known=rpc_id in RPC_PARSERS)
            if rpc_id in RPC_PARSERS:
                return
            key = (rpc_id, size)
            if key not in unknown_rpcs:
                if len(unknown_rpcs) >= 30:
                    unknown_rpcs.pop(next(iter(unknown_rpcs)))
                unknown_rpcs[key] = {"id": rpc_id, "bytes": size, "count": 0}
            item = unknown_rpcs[key]
            item["count"] += 1
            item["last"] = time.strftime("%H:%M:%S", time.gmtime())


    @emitter.on("onReceiveJSON", sync=True)
    def on_ui(api, interface_id, data):
        nonlocal tutorial_quest_active
        if interface_id == InterfaceID.AUTH or not isinstance(data, dict):
            return
        if interface_id == cbt2_setup.INTERFACE_CHAT and repeat_target:
            for k in ("m", "msg", "message", "text", "s", "i"):
                val = data.get(k)
                if isinstance(val, str) and val.strip():
                    author_field = data.get("n") or data.get("nick") or data.get("name") or data.get("author")
                    if isinstance(author_field, str) and author_field.strip():
                        _try_repeat_line(api, f"{author_field}: {val}")
                    else:
                        _try_repeat_line(api, val)
                    break

        names = {InterfaceID.NPC_DIALOG: "NPC", InterfaceID.DIALOG_NPC: "Реплика NPC",
                 InterfaceID.NOTIFICATION: "Уведомление", InterfaceID.CALL_NOTIFICATION: "Боковое уведомление",
                 InterfaceID.QUEST_TASK: "Задание", InterfaceID.CINEMATIC: "Катсцена",
                 InterfaceID.DIALOG_MENU: "Диалог", InterfaceID.SHOP_FOOD: "Меню еды",
                 InterfaceID.REWARD: "Награды", InterfaceID.CASES: "Кейсы",
                 cbt2_setup.INTERFACE_DONATE2: "Донат",
                 cbt2_setup.INTERFACE_INFO_DIALOG: "Выбор срока VIP",
                 cbt2_setup.INTERFACE_CONGRATULATE: "Поздравление",
                 cbt2_setup.INTERFACE_NEWS_HUB: "Новости"}
        with lock:
            cbt2_auto.on_receive_json(interface_id, data)
            promo.on_ui(interface_id, data)
            if quest:
                if interface_id != InterfaceID.QUEST_TASK:
                    quest.ui(interface_id, data)
                elif data.get("o") == 1 and data.get("mq") and clean(data["mq"]) != tutorial_task:
                    apply_quest(data["mq"])
            if money_transfer is not None:
                money_transfer.on_interface(interface_id, data)

            if (
                interface_id in (
                    InterfaceID.QUEST_TASK,
                    InterfaceID.CINEMATIC,
                    InterfaceID.DIALOG_MENU,
                    InterfaceID.NPC_DIALOG,
                    InterfaceID.DIALOG_NPC,
                )
                or (
                    tutorial
                    and interface_id in (
                        InterfaceID.SHOP_FOOD,
                        InterfaceID.REWARD,
                        InterfaceID.NOTIFICATION,
                        InterfaceID.CALL_NOTIFICATION,
                    )
                )
                or (
                    cbt2_auto.enabled
                    and interface_id in (
                        InterfaceID.CASES,
                        InterfaceID.REWARD,
                        InterfaceID.DONATE_MENU,
                        cbt2_setup.INTERFACE_DONATE2,
                        cbt2_setup.INTERFACE_INFO_DIALOG,
                        cbt2_setup.INTERFACE_CONGRATULATE,
                    )
                )
            ):
                payload = json.dumps(safe_interface_value(data), ensure_ascii=False, separators=(",", ":"))
                if len(payload) > 2400:
                    payload = payload[:2400] + " … [сокращено]"
                event = {"id": interface_id, "name": names.get(interface_id, f"UI#{interface_id}"), "json": payload}
                if not interface_events or any(interface_events[-1][key] != value for key, value in event.items()):
                    event["time"] = time.strftime("%H:%M:%S", time.gmtime())
                    interface_events.append(event)

            if data.get("c") == 1 and data.get("o") != 1 and interface_id in names:
                if interface_id == InterfaceID.QUEST_TASK:
                    tutorial_quest_active = False

                if interface_id == InterfaceID.NPC_DIALOG:
                    npc_keys.clear()

                screen.pop(names[interface_id], None)
                buttons.pop(names[interface_id], None)
            if interface_id not in (20, 29, 94) and (
                (not world_seen or tutorial) and interface_id not in names
                or interface_id in (InterfaceID.CINEMATIC, InterfaceID.DIALOG_MENU)
            ):
                values = strings(data)
                if values:
                    unknown_ui.append(f"Интерфейс {interface_id}: " + " | ".join(values)[:1800])


    def note(message):
        events.append(message)

    def _log_engine(message):
        try:
            stamp = time.strftime("[%H:%M:%S]")
            engine_log.append(f"{stamp} {message}"[:320])
        except Exception:
            pass

    _THREAD_CONTEXT.log_fn = _log_engine
    map_recorder = None
    map_capture_error = False

    def _on_parsed_packet(result):
        nonlocal map_capture_error
        if map_recorder is not None:
            try:
                map_recorder.observe(result)
            except (OSError, RuntimeError, map_capture.sqlite3.Error) as exc:
                if not map_capture_error:
                    note("Ошибка записи карты: " + type(exc).__name__)
                    map_capture_error = True
        if not isinstance(result, dict):
            return
        ptype = result.get("type")
        if ptype == "disconnection_notification":
            reason = result.get("reason") or "без причины"
            note(f"Сервер прислал отключение: {str(reason)[:200]}")
        elif ptype == "rpc":
            if world_seen and not tutorial and not cbt2_auto.is_active():
                return
            parsed = result.get("parsed_payload")
            label = parsed.get("state") if isinstance(parsed, dict) else None
            if not world_seen or tutorial:
                payload = result.get("payload") or b""
                rid = result.get("rpc_id")
                text = f"RPC← id={rid}" + (f" {label}" if label else " неизвестен")
                if isinstance(parsed, dict):
                    rest = {key: value for key, value in parsed.items() if key != "state"}
                    if rest:
                        text += f" {str(rest)[:200]}"
                elif payload:
                    text += f" payload={bytes(payload)[:24].hex()}"
                _log_engine(text)
            if label == "client_message" and isinstance(parsed, dict):
                message = next((parsed[key] for key in ("message", "text", "msg")
                                if isinstance(parsed.get(key), str) and parsed[key].strip()), None)
                if message is not None:
                    note("Сообщение сервера: " + clean(message)[:500])
                    lowered = message.casefold()
                    if "загрузк" in lowered and "сервер" in lowered:
                        record_failure("server_loading", "SERVER_LOADING",
                                       "«" + clean(message)[:200] + "» — сервер перезапускается, "
                                       "вход временно невозможен")
                else:
                    note("Сообщение сервера получено, текст недоступен в разобранных данных")
        elif ptype == "interface_sync":
            if not world_seen or tutorial:
                _log_engine(f"UI← id={result.get('interface_id')} {str(result.get('json'))[:120]}")

    def record_failure(code, stage, reason):
        nonlocal network_failure, last_failure
        with lock:
            if network_failure == "client_update_required":
                return
            network_failure = code
            last_failure = {"code": code, "stage": clean(stage), "reason": clean(reason)}
            note(f"{code}: {last_failure['stage']} — {last_failure['reason']}")

    @emitter.on("onHandshakeFailed", sync=True)
    def on_handshake_failed(api, stage, reason, ip, port):
        if stage == "transport":
            code = "transport_error"
            if proxy:
                reason = "Ошибка транспорта при подключении через прокси"
        elif stage == "invalid_password":
            code = "connection_rejected"
        elif str(reason).lower().startswith("no "):
            code = "handshake_timeout"
        else:
            code = "connection_failed"
        record_failure(code, stage, reason)

    @emitter.on("onKick", sync=True)
    def on_kick(api, reason_code):
        nonlocal last_kick_reason
        with lock:
            last_kick_reason = reason_code
        reasons = {1: "Несовместимая версия", 2: "Ник уже подключён",
                   3: "Несовместимая версия мода", 4: "Нет свободных слотов",
                   10: "Отказ сервера (проверка версии/полей join)"}
        variant = ""
        try:
            cur_idx = brversion.reject_session_variant(api.session)
            if cur_idx is not None:
                variant = f" (вариант join «{brversion.variant_name(cur_idx)}» отклонён)"
        except Exception:
            pass
        record_failure("connection_rejected", "CONNECTION_REJECTED",
                       f"{reason_code}: {reasons.get(reason_code, 'Неизвестный код отказа')}{variant}")
        if not api.session._init_game_received.is_set():
            api.session.connected = False

    @emitter.on("onServerTimeout", sync=True)
    def on_server_timeout(api, elapsed, timeout):
        record_failure("server_timeout", "receive", f"Нет пакетов {elapsed:.1f} с (лимит {timeout:.1f} с)")

    @emitter.on("onconnect", sync=True)
    def on_connected(api):
        nonlocal network_failure, world_seen
        with lock:
            network_failure = None
            world_seen = False
            note("INIT_GAME получен: сетевое соединение установлено")
        try:
            brversion.pin_session_variant(api.session)
        except Exception:
            pass

    @emitter.on("onReceiveJSON", key=InterfaceID.SPAWN_SELECT, sync=True)
    def on_spawn_menu(api, interface_id, data):
        nonlocal spawn_options
        if not isinstance(data, dict):
            return
        with lock:
            if data.get("c") == 1:
                spawn_options = None
                note("Меню спавна закрыто сервером")
            elif isinstance(data.get("m"), list):
                spawn_options = data["m"]
                note("Получено меню выбора спавна")

    @emitter.on("onSpawn", sync=True)
    def on_spawn(api):
        nonlocal spawn_queued, spawn_options
        with lock:
            spawn_queued = True
            spawn_options = None
            cbt2_auto.on_spawn()
            note("Движок отправил RPC_SPAWN и запустил синхронизацию")

    @emitter.on("OnSetPlayerHealth", sync=True)
    def on_promo_health(api, health):
        promo.on_training_health(health)

    @emitter.on("OnSetPosition", sync=True)
    def on_position(api, x, y, z):
        nonlocal server_position
        with lock:
            server_position = [x, y, z]
            note("Сервер прислал координаты")

    @emitter.on("onRegistrationState", sync=True)
    def on_registration(api, state):
        with lock:
            cbt2_auto.on_registration_state(state)
            note("Авторизация: " + str(state))

    @emitter.on("onCinematic", sync=True)
    def on_cinematic(api, name):
        nonlocal tutorial_seen
        promo.on_cinematic_started()
        with lock:
            if str(name).casefold().startswith("cin_ftue"):
                tutorial_seen = True
            screen["Катсцена"] = clean(name) or "(без названия)"
            note("Получена катсцена")

    @emitter.on("disconnect", sync=True)
    def on_disconnect(api):

        nonlocal spawn_options, spawn_queued, server_position, network_failure, last_failure
        nonlocal tutorial_seen, tutorial_quest_active, tutorial_skip_attempted, tutorial_skip_error
        nonlocal tutorial_skip_attempts, tutorial_skip_last_at
        nonlocal tutorial_confirmation_attempted, tutorial_confirmation_sent
        nonlocal tutorial_task
        nonlocal frozen, checkpoint, inventory, character, control_result, players_view
        nonlocal race_checkpoint, nearby_labels, nearby_pickups, pickup_scan, next_label_scan, world_seen
        with lock:
            world_seen = False
            frozen = checkpoint = inventory = character = control_result = players_view = None
            race_checkpoint = None
            map_icons.clear()
            nearby_labels = []
            nearby_pickups = []
            pickup_scan = None
            next_label_scan = 0.0
            npc_keys.clear()
            tutorial_seen = False
            tutorial_quest_active = False
            tutorial_skip_attempted = False
            tutorial_skip_attempts = 0
            tutorial_skip_last_at = 0.0
            tutorial_skip_error = False
            tutorial_confirmation_attempted = False
            tutorial_confirmation_sent = False
            tutorial_task = None
            if quest:
                quest.reset()
            if network_failure is None:
                network_failure = "disconnected"
                last_failure = {"code": "disconnected", "stage": "receive",
                                "reason": "Получено уведомление сервера об отключении"}
            spawn_options = None
            spawn_queued = False
            server_position = None
            cbt2_auto.reset_on_disconnect()
            screen.clear()
            buttons.clear()
            textdraws.clear()

            recent_text.clear()
            unknown_ui.clear()
            promo.on_cinematic_skipped()
            note("Соединение закрыто")

    bot = None

    def is_stopping():
        return stopping or (stop_event is not None and stop_event.is_set())

    def stop(signum=None, frame=None):
        nonlocal stopping
        stopping = True
        if stop_event is not None:
            stop_event.set()
        try:
            if bot is not None:
                if bot.session.connected:
                    bot.session.send_disconnection_notification()
                if not bot.session._init_game_received.is_set():
                    bot.session.connected = False
        except Exception:
            pass

    if handle is not None:
        handle._register_stop_callback(stop)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)

    last_disk_poll_at = 0.0

    def manual_control_pending():
        if promo.active:
            return True
        if handle is not None and handle.has_manual_control():
            return True
        if handle is not None and time.monotonic() - last_disk_poll_at < 2.0:
            return False
        if not control_request.exists():
            return False
        try:
            return json.loads(control_request.read_text()).get("action") != "scheduled_chat"
        except (OSError, ValueError, AttributeError):
            return True

    control_dirty = False

    def _run_single_control(api, auth_state, job):
        nonlocal control_result, control_dirty, players_view, follow_target, follow_active, repeat_target
        try:
            action = job["action"]
            value = job.get("value")
            if time.time() - job["time"] > 15 and action not in ("follow", "repeat"):
                raise ValueError("Запрос устарел")
            if action == "promo":
                if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{16}", value):
                    raise ValueError("Некорректный ID запуска промокода")
                if not promo.start(value):
                    raise ValueError("Промокод уже обрабатывается")
                result = "Запущена обработка NGRSK"
            elif promo.active and action in ("chat", "scheduled_chat", "dialog", "inventory", "npc", "textdraw"):
                raise ValueError("Дождитесь завершения обработки промокода")
            elif action in ("follow", "repeat"):
                if value is None or (isinstance(value, str) and value.strip().casefold() in ("", "стоп", "stop", "выкл", "off")):
                    if action == "follow":
                        follow_target = None
                        follow_active = False
                        try:
                            api.StopMoveToCoord()
                        except Exception:
                            pass
                        api.session._bbot_need_world_sync = bool(tutorial)
                        _set_session_fps(api.session, 25 if tutorial else (6 if getattr(api.session, "_bbot_in_world", False) else 15))
                    else:
                        repeat_target = None
                        api.session._bbot_repeat_active = False
                        with lock:
                            kept = [item for item in paced_chat_queue if item[2] != "repeat"]
                            paced_chat_queue.clear()
                            paced_chat_queue.extend(kept)
                    result = "Слежение выключено" if action == "follow" else "Повтор текста выключен"
                elif isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_\[\]]{1,32}", value.strip()):
                    nick = value.strip().casefold()
                    if action == "follow":
                        follow_target = nick
                        follow_active = False
                        api.session._bbot_need_world_sync = True
                        _set_session_fps(api.session, 20)
                        result = f"Слежение включено за {value.strip()} — бот идёт за ним в реальном времени"
                    else:
                        repeat_target = nick
                        api.session._bbot_repeat_active = True
                        result = f"Повтор текста включён — боты повторяют сообщения {value.strip()} с интервалом 1 сек."
                else:
                    raise ValueError("Некорректный ник")
            else:
                if auth_state not in ("authenticated", "submitted"):
                    raise ValueError("Авторизация ещё не завершена")
                if action in ("chat", "scheduled_chat"):
                    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 240:
                        raise ValueError("Некорректный текст")
                    if action == "scheduled_chat":
                        with lock:
                            confirmed = auth_state == "authenticated" or (auth_state == "submitted" and world_seen)
                            cbt2_ready = cbt2_auto.is_ready_for_autotext()
                        if not cbt2_ready:
                            raise ValueError("Автотекст отложен: идёт автопрокачка CBT2")
                        if not confirmed or not is_allowed_autotext(value):
                            raise ValueError("Автотекст недоступен: нужен подтверждённый вход и разрешённый текст (/v, обычный чат)")
                        delay = enqueue_or_send_paced_chat(api, value, "scheduled_chat")
                        result = (
                            f"Автотекст запланирован через {delay:.1f} сек."
                            if delay > 0.01
                            else "Автотекст передан движку"
                        )
                    else:
                        enqueue_or_send_paced_chat(api, value, "chat")
                        result = "Сообщение передано движку"
                elif action == "walk":
                    if not isinstance(value, list) or len(value) != 3 or not all(type(v) in (float, int) and math.isfinite(v) for v in value):
                        raise ValueError("Некорректные координаты")
                    with lock:
                        blocked = frozen
                    if blocked is True:
                        raise ValueError("Сервер заблокировал управление")
                    if api.getbotsyncstate() != "onfoot":
                        raise ValueError("Персонаж не пешком")
                    movement_id = api.MoveToCoord(*value, mode="walk", stop_on_dialog=True)
                    result = f"Движение запущено: ID {movement_id}"
                elif action == "halt":
                    result = "Движение остановлено" if api.StopMoveToCoord() else "Нет активного движения"
                elif action == "players":
                    names = api.getallplayers()
                    nearby = api.getplayers()
                    with lock:
                        players_view = clean(f"Известно игроков: {len(names)}. В зоне стрима: {len(nearby)}.\n"
                                             + "\n".join(f"{pid}: {player.name}" for pid, player in list(nearby.items())[:30]))
                    result = "Список игроков обновлён"
                elif action == "inventory":
                    if not api.open_inventory():
                        raise ValueError("Инвентарь не запрошен")
                    result = "Инвентарь запрошен; обновите просмотр"
                elif action == "npc":
                    with lock:
                        offered = type(value) is int and value in npc_keys
                    if not offered:
                        raise ValueError("NPC не предлагает эту кнопку")
                    api.send_npc_dialog_response(value)
                    result = "Ответ NPC передан движку"
                elif action == "textdraw":
                    with lock:
                        offered = type(value) is int and value in textdraws and textdraws[value][1]
                    if not offered:
                        raise ValueError("TextDraw не доступен для выбора")
                    api.sendClickTextdraw(value)
                    result = "Нажатие передано движку"
                elif action == "dialog":
                    dialog = api.GetDialog()
                    if not dialog or dialog.get("dialog_id") in (None, -1, 65535) or dialog.get("dialog_id") != job.get("dialog_id") or dialog.get("updated_at") != job.get("dialog_updated"):
                        raise ValueError("Диалог изменился или закрыт")
                    style = dialog.get("dialog_style")
                    if value == -1:
                        sent = api.SendDialogResponse(r=0, i="")
                    elif style in (2, 4, 5) and type(value) is int and value >= 0:
                        sent = api.SendDialogResponse(r=1, l=value)
                    elif style == 0 and value == 0:
                        sent = api.SendDialogResponse(r=1, i="")
                    else:
                        raise ValueError("Этот тип ответа не поддержан")
                    result = "Ответ диалогу передан движку" if sent else "Ответ не отправлен"
                else:
                    raise ValueError("Неизвестное действие")
        except Exception as exc:
            result = "Действие не выполнено: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        with lock:
            control_result = clean(result)
            control_dirty = True
            note(control_result)

    def execute_control(api, auth_state):
        nonlocal last_disk_poll_at
        handled_any = False
        if handle is not None:
            while True:
                job = handle.pop_control()
                if job is None:
                    break
                handled_any = True
                _run_single_control(api, auth_state, job)
        now_poll = time.monotonic()
        if handle is not None and (handled_any or now_poll - last_disk_poll_at < 2.0):
            return
        last_disk_poll_at = now_poll
        if not control_request.exists():
            return
        try:
            disk_job = json.loads(control_request.read_text())
        except (OSError, ValueError):
            return
        finally:
            control_request.unlink(missing_ok=True)
        _run_single_control(api, auth_state, disk_job)

    def follow_tick(api):
        nonlocal follow_active, follow_last_point, follow_last_walk
        if not follow_target:
            return
        try:
            me = api.getbotposition()
            target = None
            for player in api.getplayers().values():
                if normalize(player.name) == follow_target:
                    target = player
                    break
            now = time.monotonic()
            if target is None or me is None:
                if follow_active and now - follow_last_walk > 4.0:
                    api.StopMoveToCoord()
                    follow_active = False
                return
            tx, ty, tz = float(target.x), float(target.y), float(target.z)
            mx, my, mz = float(me[0]), float(me[1]), float(me[2])
            dist = math.dist((mx, my, mz), (tx, ty, tz))
            if dist <= 250.0 or (follow_active and dist <= 300.0):
                follow_active = True
                if dist <= 1.55:
                    follow_last_walk = now
                    return
                if api.getbotsyncstate() != "onfoot":
                    return
                # Small velocity lead while target is actively moving so bots track current path, not old spot
                vx = float(getattr(target, "velocity_x", 0.0) or 0.0)
                vy = float(getattr(target, "velocity_y", 0.0) or 0.0)
                vel_age = now - float(getattr(target, "_last_velocity_time", 0.0) or 0.0)
                if 0.0 <= vel_age <= 0.45 and (vx or vy):
                    lead_x = tx + max(-1.8, min(1.8, vx * 0.2))
                    lead_y = ty + max(-1.8, min(1.8, vy * 0.2))
                else:
                    lead_x, lead_y = tx, ty
                point = (lead_x, lead_y, tz)
                desired_delay = 0.58 if dist > 6.5 else 0.44
                cm = getattr(api.session.players.bot, "coord_movement", None)
                steered_in_place = False
                if cm is not None and hasattr(cm, "_lock"):
                    with cm._lock:
                        active_mv = getattr(cm, "_active", None)
                        if isinstance(active_mv, dict):
                            active_mv["target_position"] = point
                            active_mv["base_target"] = point
                            active_mv["coord_delay"] = desired_delay
                            if active_mv.get("phase") == "braking" and dist > 2.1:
                                active_mv["phase"] = "cruise"
                                active_mv["phase_started_at"] = now
                            steered_in_place = True
                if not steered_in_place:
                    api.MoveToCoord(
                        *point,
                        mode="walk",
                        coord_delay=desired_delay,
                        accel_time=0.15,
                        brake_time=0.12,
                        completion_distance=1.45,
                        movement_direction_control=(True, True, 0),
                        movement_keys_mode="always:8",
                        stop_on_dialog=True,
                    )
                follow_last_point = point
                follow_last_walk = now
            elif follow_active and dist > 300.0:
                api.StopMoveToCoord()
                follow_active = False
        except Exception:
            pass

    last_report_hash = None
    last_state = None
    last_cbt2_sig = None
    last_snapshot_at = 0.0
    last_disk_write_at = 0.0
    current_state_value = "connecting"
    state_path = status.with_name("state.json")

    def build_status_snapshot(state_override=None):
        with lock:
            st = state_override if state_override is not None else current_state_value
            cbt2_ready = cbt2_auto.is_ready_for_autotext()
            in_world = st in ("authenticated", "submitted") and world_seen
            return {
                "state": st, "in_world": in_world, "cbt2_autotext_ready": cbt2_ready,
                "failure": last_failure, "spawn_options": spawn_options,
                "client_version_endpoint": brversion.is_version_endpoint(account["ip"], account["port"]),
                "client_version": version_used,
                "client_join_variant": (
                    brversion.variant_name(getattr(bot.session, "_br_variant_index", None))
                    if bot is not None else None
                ),
                "last_kick_reason": last_kick_reason,
                "cbt2_setup": cbt2_auto.snapshot(),
                "promo": promo.snapshot,
                "cbt2_money_transfer": money_transfer.snapshot() if money_transfer is not None else None,
                "tutorial_task": tutorial_task if tutorial else None,
                "tutorial_stage": quest.stage if quest else None,
                "tutorial_trace": list(tutorial_trace) if tutorial else [],
                "route_progress": quest.progress() if quest else None,
                "tutorial": (quest.status if quest else
                             "skip_error" if tutorial_skip_error else
                             "confirmation_sent" if tutorial_confirmation_sent else
                             "confirmation_failed" if tutorial_confirmation_attempted else
                             "skip_attempted" if tutorial_skip_attempted else "waiting_quest")
                            if mode == "auto" and (tutorial or tutorial_seen) else None,
                "spawn_queued": spawn_queued, "position": server_position,
                "events": list(events),
                "engine_log": list(engine_log)[-24:],
                "character": character, "frozen": frozen, "checkpoint": checkpoint,
                "race_checkpoint": race_checkpoint, "map_icons": dict(list(map_icons.items())[:30]),
                "nearby_labels": nearby_labels, "nearby_pickups": nearby_pickups,
                "pickup_scan": pickup_scan,
                "inventory": inventory, "players_view": players_view, "control_result": control_result,
                "follow_target": follow_target, "follow_active": follow_active,
                "repeat_target": repeat_target,
                "repeat_debug": dict(repeat_debug),
                "interface_events": list(interface_events),
                "interaction_events": list(interaction_events),

                "unknown_rpcs": list(unknown_rpcs.values()),
                "test_timeline": list(test_timeline) if tutorial_test else None,

                "screen_text": [f"{key}: {value}" for key, value in screen.items() if value]
                    + [f"TextDraw {key}: {value[0]}" for key, value in list(textdraws.items())[:100] if value[0]]
                    + list(recent_text) + list(unknown_ui),
                "screen_buttons": [f"{key}: {label}" for key, labels in buttons.items() for label in labels]
                    + [f"TextDraw {key}: {value[0] or '(без названия)'}" for key, value in list(textdraws.items())[:100] if value[1]]
                    + [f"Спавн: {item}" for item in (spawn_options or [])[:50] if type(item) is int],
            }

    if handle is not None:
        handle._register_status_builder(build_status_snapshot)

    def report(state, *, force_disk=False):
        nonlocal last_report_hash, last_state, last_cbt2_sig, last_snapshot_at, last_disk_write_at
        nonlocal world_seen, control_dirty, current_state_value
        now = time.monotonic()
        with lock:
            current_state_value = state
            cbt2_ready = cbt2_auto.is_ready_for_autotext()
            if state in ("authenticated", "submitted") and server_position is not None:
                if tutorial_task or (cbt2_auto.is_cbt_server and cbt2_auto.world_settled and spawn_queued and spawn_options is None):
                    world_seen = True
            in_world = state in ("authenticated", "submitted") and world_seen
            was_control_dirty = control_dirty
            control_dirty = False
            cbt2_sig = (
                cbt2_auto.state,
                cbt2_ready,
                cbt2_auto.world_settled,
                cbt2_auto.vip_claimed,
                cbt2_auto.known_level,
                cbt2_auto.cases_opened,
                cbt2_auto.total_prizes_rolled,
                cbt2_auto.dodge_count,
                cbt2_auto.failed_stage,
                cbt2_auto.trace_seq,
            )
        settled_idle = bool(in_world and not cbt2_auto.is_active())
        if bot is not None and hasattr(bot, "session"):
            prev_settled = getattr(bot.session, "_bbot_in_world", False)
            bot.session._bbot_in_world = settled_idle
            if settled_idle and not prev_settled and not tutorial and not follow_target:
                _set_session_fps(bot.session, 6)
                _malloc_trim()
        state_obj = {
            "state": state,
            "in_world": in_world,
            "cbt2_autotext_ready": cbt2_ready,
            "cbt2_state": cbt2_auto.state,
            "cbt2_dodge_won": cbt2_auto.dodge_won,
            "cbt2_dodge_count": cbt2_auto.dodge_count,
            "cbt2_cases_opened": cbt2_auto.cases_opened,
            "cbt2_prizes_rolled": cbt2_auto.total_prizes_rolled,
            "cbt2_reward_verified": cbt2_auto.reward_verified,
            "cbt2_reward_items_total": cbt2_auto.reward_items_total,
            "cbt2_reward_sample_names": list(cbt2_auto.reward_sample_names),
            "follow_target": follow_target,
            "repeat_target": repeat_target,
        }
        if handle is not None:
            handle.state_snapshot = state_obj
        summary = (
            state,
            in_world,
            cbt2_ready,
            cbt2_auto.state,
            cbt2_auto.cases_opened,
            cbt2_auto.total_prizes_rolled,
            cbt2_auto.dodge_count,
        )
        changed = summary != last_state
        cbt2_changed = cbt2_sig != last_cbt2_sig
        if changed or force_disk:
            state_tmp = state_path.with_suffix(".tmp")
            state_tmp.write_text(json.dumps(state_obj, separators=(",", ":")))
            state_tmp.replace(state_path)
            last_state = summary
        if handle is not None and (changed or cbt2_changed or was_control_dirty or force_disk):
            handle.invalidate_status_cache()
        should_write_disk = (
            changed
            or cbt2_changed
            or was_control_dirty
            or force_disk
            or tutorial
            or not settled_idle
            or (handle is None and now - last_disk_write_at >= 15.0)
        )
        if not should_write_disk:
            return
        # The faster tutorial controller must not serialize the full diagnostic
        # history four times a second. Keep the prior ~1s snapshot cadence,
        # but never suppress state changes, manual actions or final reports.
        if (tutorial_test and in_world and now - last_snapshot_at < 1.0
                and not (changed or cbt2_changed or was_control_dirty or force_disk)):
            return
        last_cbt2_sig = cbt2_sig
        last_snapshot_at = now
        details = build_status_snapshot(state)
        if handle is not None:
            # Keep eager snapshot only while transitioning or upon final exit; settled bots build lazily on demand
            if force_disk or not settled_idle:
                handle.status_snapshot = details
            else:
                handle.status_snapshot = None
        payload = json.dumps(details, ensure_ascii=False, separators=(",", ":"))
        payload_hash = hash(payload)
        if payload_hash == last_report_hash and not force_disk:
            last_disk_write_at = now
            return
        tmp = status.with_suffix(".tmp")
        tmp.write_text(payload)
        tmp.replace(status)
        last_report_hash = payload_hash
        last_disk_write_at = now

    device_seed = account.get("device_seed") or f"{account['ip']}:{account['port']}:{account['nick']}"
    version_used = None

    def try_version_fallback():
        nonlocal fallback_attempted, version_used, network_failure, last_failure, last_kick_reason
        # Only CBT sessions have alternative join profiles.
        if not brversion.is_version_endpoint(account["ip"], account["port"]):
            return False
        with lock:
            if (is_stopping() or fallback_attempted or auth_opened
                    or network_failure == "client_update_required" or last_kick_reason not in (1, 3, 10)):
                return False
            fallback_attempted = True
        try:
            bot.api.disconnect()
        except Exception:
            pass
        prev_idx = getattr(bot.session, "_br_last_variant_index", None)
        next_idx = 0 if prev_idx is None else (prev_idx + 1) % len(brversion.JOIN_VARIANTS)
        version_used = brversion.attach_session_join(
            bot.session, account["ip"], int(account["port"]),
            note=lambda m: (note(m), _log_engine(m)),
            game_mode=mode,
            variant_index=next_idx,
        )
        with lock:
            network_failure = None
            last_failure = None
            last_kick_reason = None
            note("Автопереключение профиля версии клиента после отказа сервера")
        report("connecting")
        return bool(bot.api.connect())

    bot = None
    try:
        endpoint = f"{account['ip']}:{account['port']}"
        if mode == "existing" and map_capture.configured_endpoint() == endpoint:
            try:
                map_recorder = map_capture.MapCapture(DATA, endpoint)
                note("Пассивный сбор объектов карты включён")
            except (OSError, map_capture.sqlite3.Error) as exc:
                note("Не удалось открыть сбор карты: " + type(exc).__name__)
        report("connecting", force_disk=True)
        try:
            sync_sched = (
                tutorial_scheduler(PlayerSyncScheduler, quest, lock)
                if tutorial
                else PlayerSyncScheduler(
                    rate_player=0.22,
                    sync_idle_after_min=4.0,
                    sync_idle_after_max=6.0,
                    sync_idle_backoff_factor_min=1.25,
                    sync_idle_backoff_factor_max=1.35,
                    player_idle_interval_multiplier_min=1.8,
                    player_idle_interval_multiplier_max=2.2,
                )
            )
            bot = HeadlessBot(
                account["ip"], account["port"], account["nick"],
                sync_scheduler=sync_sched,
                fps=25 if tutorial else 15,
                proxy_address=proxy,
                json_ui=JsonUIConfig(console_output=False, auto_close_cinematic=not tutorial),
                registration=RegistrationConfig(
                    enabled=True, auto_login=(mode == "existing"), password=account["password"]
                ),
                local_emitter=emitter,
                log_fn=_log_engine,
                pkt_hook=_on_parsed_packet,
                need_world_sync=bool(tutorial),
            )
            bot.session._bbot_map_capture = map_recorder is not None
        except Exception:
            if not proxy:
                raise
            record_failure("transport_error", "proxy", "Не удалось настроить SOCKS5-прокси с UDP")
            report("transport_error", force_disk=True)
            return 1
        version_used = brversion.attach_session_join(
            bot.session, account["ip"], int(account["port"]),
            note=lambda m: (note(m), _log_engine(m)),
            game_mode=mode,
        )
        brversion.configure_session(
            bot.session, account["ip"], int(account["port"]), device_seed,
            engine_dir=ENGINE, emitter=emitter, log_fn=_log_engine, note_fn=note,
            http_port_override=http_port_override,
        )
        if quest:
            quest.bind(bot.api)
        original_handle = bot.session.registration.handle

        def handle_auth(packet):
            nonlocal auth_block, auth_opened
            if packet.get("interface_id") == InterfaceID.AUTH:
                payload = packet.get("json")
                if isinstance(payload, dict):
                    if payload.get("o") == 1:
                        with lock:
                            auth_opened = True
                    if mode == "existing" and (
                        (payload.get("o") == 1 and payload.get("r") == 0)
                        or (payload.get("t") == 3 and bot.session.registration.status()["pending"] == "login")
                    ):
                        auth_block = "registration_required"
                        return
                    if mode == "auto" and payload.get("o") == 1 and payload.get("r") == 1:
                        auth_block = "nickname_taken"
                        return
            if auth_block is None:
                original_handle(packet)

        bot.session.registration.handle = handle_auth
        connected_ok = bot.api.connect()
        if network_failure == "client_update_required":
            report(network_failure, force_disk=True)
            return 1
        if not connected_ok and last_kick_reason in (1, 3, 10):
            connected_ok = try_version_fallback()
        if not connected_ok:
            if not (bot.session.is_reconnecting() or bot.session.is_handshake_recovery_pending()):
                report(network_failure or "connection_failed", force_disk=True)
                return 1
        while not is_stopping():
            next_chat_wait = None
            if network_failure == "client_update_required":
                report(network_failure, force_disk=True)
                return 1
            if auth_block is not None:
                report(auth_block, force_disk=True)
                return 1
            if bot.session.is_reconnecting():
                promo.fail("Соединение прервано")
                report("connecting")
            elif network_failure is not None:
                if try_version_fallback():
                    continue
                report(network_failure, force_disk=True)
                return 1
            elif bot.api.is_connected():
                queued_spawn = handle.pop_spawn() if handle is not None else None
                if queued_spawn is None and (handle is None or spawn_options is not None) and request.exists():
                    try:
                        queued_spawn = json.loads(request.read_text())["id"]
                    finally:
                        request.unlink(missing_ok=True)
                if queued_spawn is not None:
                    spawn_id = queued_spawn
                    with lock:
                        offered = spawn_options is not None and any(
                            type(item) is int and item == spawn_id for item in spawn_options
                        )
                    if offered:
                        sent = bot.api.select_spawn(spawn_id)
                        with lock:
                            note(f"Выбор спавна {spawn_id}: " + ("поставлен в очередь" if sent else "не отправлен"))
                    else:
                        with lock:
                            note("Выбор спавна отклонён: ID не подтверждён меню")
                auth_state = bot.session.registration.status()["state"]
                now_mono = time.monotonic()
                dialog_now = bot.api.GetDialog()
                auto_skip_prologue = bool(
                    skip_prologue and (mode == "auto" or cbt2_auto.is_cbt_server) and not tutorial
                )
                with lock:
                    send_stopq = (
                        auto_skip_prologue
                        and tutorial_quest_active
                        and not tutorial_confirmation_sent
                        and not tutorial_skip_error
                        and not is_tutorial_confirmation(dialog_now)
                        and now_mono >= cbt2_auto._cinematic_until
                        and tutorial_skip_attempts < 3
                        and (not tutorial_skip_attempted or now_mono - tutorial_skip_last_at >= 3.5)
                        and auth_state in ("submitted", "authenticated")
                    )
                    if send_stopq:
                        tutorial_skip_attempted = True
                        tutorial_skip_attempts += 1
                        tutorial_skip_last_at = now_mono
                if send_stopq:
                    try:
                        bot.api.sendchat("/stopq")
                        with lock:
                            note("Пролог: команда /stopq передана движку; результат не подтверждён")
                    except Exception as exc:
                        with lock:
                            tutorial_skip_error = True
                            note("Пролог: ошибка отправки /stopq (" + type(exc).__name__ + ")")
                if (
                    auto_skip_prologue
                    and tutorial_skip_attempted
                    and not tutorial_skip_error
                    and not tutorial_confirmation_attempted
                    and auth_state in ("submitted", "authenticated")
                ):
                    dialog = bot.api.GetDialog()
                    if is_tutorial_confirmation(dialog):
                        tutorial_confirmation_attempted = True
                        try:
                            tutorial_confirmation_sent = bool(bot.api.SendDialogResponse(r=1, i=""))
                            with lock:
                                note("Пролог: подтверждение «Прекратить» передано движку"
                                     if tutorial_confirmation_sent else "Пролог: подтверждение не отправлено")
                        except Exception as exc:
                            with lock:
                                note("Пролог: ошибка подтверждения (" + type(exc).__name__ + ")")
                if quest and auth_state in ("authenticated", "submitted"):
                    with lock:
                        if manual_control_pending():
                            quest.manual()
                        quest.tick(frozen, checkpoint, map_icons)
                previous_promo = promo.snapshot
                execute_control(bot.api, auth_state)
                api = bot.api
                promo.tick(
                    api,
                    spawned=(auth_state in ("authenticated", "submitted")
                             and (spawn_queued or world_seen) and spawn_options is None),
                    training_active=(promo.active and
                                     (tutorial_quest_active or (mode == "auto" and api.getbothealth() == 50))),
                )
                if promo.snapshot is not previous_promo:
                    control_dirty = True
                next_chat_wait = None if promo.active else flush_paced_chat(api)
                with lock:
                    sq = spawn_queued
                    so = spawn_options
                    sp = server_position
                    t_seen = tutorial_seen
                    t_active = tutorial_quest_active
                    t_task = tutorial_task
                    t_conf = tutorial_confirmation_sent
                    skip_busy = bool(
                        auto_skip_prologue
                        and tutorial_quest_active
                        and not tutorial_confirmation_sent
                        and not tutorial_skip_error
                    )
                cbt2_auto.tick(
                    api,
                    auth_state=auth_state,
                    spawn_queued=sq,
                    spawn_options=so,
                    server_position=sp,
                    tutorial_mode=tutorial,
                    tutorial_seen=t_seen,
                    tutorial_quest_active=t_active,
                    tutorial_task=t_task,
                    tutorial_confirmation_sent=t_conf,
                    tutorial_skip_busy=skip_busy,
                    manual_busy=manual_control_pending(),
                )
                bot_level = max(int(api.session.players.get_bot_score() or 0), int(cbt2_auto.known_level or 0))
                if money_transfer is not None:
                    money_transfer.tick(
                        api,
                        auth_state=auth_state,
                        level=bot_level,
                        progression_state=cbt2_auto.state,
                        bc_balance=cbt2_auto.bc_balance,
                        spawn_position=sp,
                        manual_busy=manual_control_pending(),
                    )
                follow_tick(api)
                dialog = api.GetDialog()
                character = {
                    "id": api.getbotid(), "position": api.getbotposition(),
                    "target": api.getbottargetposition(), "interior": api.getbotinterior(),
                    "health": api.getbothealth(), "armour": api.getbotarmour(),
                    "money": api.getbotmoney(), "skin": api.getbotskin(),
                    "level": bot_level if bot_level > 0 else None,
                    "sync": api.getbotsyncstate(),
                    "dialog": safe_interface_value(dialog) if dialog else None,
                }
                if tutorial and time.monotonic() >= next_label_scan:
                    next_label_scan = time.monotonic() + 5.0
                    position = character["position"]
                    labels = []
                    try:
                        for label_id, label in api.getall3dtextlabels().items():
                            if label.get("attached_player_id") != 65535 or label.get("attached_vehicle_id") != 65535:
                                continue
                            point = (label["x"], label["y"], label["z"])
                            distance = math.dist(position, point)
                            if distance <= 100:
                                labels.append({"id": label_id, "text": clean(label.get("text"))[:120],
                                               "position": [round(v, 2) for v in point], "distance": round(distance, 1)})
                        labels = sorted(labels, key=lambda item: item["distance"])[:10]
                        with lock:
                            old = {item["id"] for item in nearby_labels}
                            for item in labels:
                                if item["id"] not in old:
                                    tutorial_trace.append(f"3D label {item['id']}: {item['text']} {item['position']}")
                            nearby_labels = labels
                    except (ValueError, TypeError, KeyError, RuntimeError):
                        pass
                    try:
                        pickups = []
                        all_pickups = api.getallpickups()
                        for pickup_id, pickup in all_pickups.items():
                            point = (pickup["x"], pickup["y"], pickup["z"])
                            distance = math.dist(position, point)
                            if distance <= 25:
                                pickups.append({"id": pickup_id, "model": pickup["model_id"],
                                                "type": pickup["spawn_type"],
                                                "position": [round(v, 2) for v in point],
                                                "distance": round(distance, 2)})
                        with lock:
                            pickup_scan = {"state": "ok", "total": len(all_pickups), "within_25m": len(pickups)}
                            nearby_pickups = sorted(pickups, key=lambda item: item["distance"])[:15]
                    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
                        with lock:
                            nearby_pickups = []
                            pickup_scan = {"state": "error", "error": type(exc).__name__}
                report(auth_state)
            elif bot.session.is_handshake_recovery_pending():
                report("connecting")
            else:
                report("disconnected", force_disk=True)
                return 1
            settled_loop = bool(
                getattr(bot.session, "_bbot_in_world", False)
                and not tutorial
                and not follow_target
            )
            if bot.session.is_handshake_recovery_pending():
                next_chat_wait = None
            loop_delay = (
                0.15
                if follow_target
                else 0.2
                if (
                    cbt2_auto.is_active() or promo.active
                    or (money_transfer is not None and money_transfer.state not in ("done", "partial", "disabled"))
                    or (skip_prologue and (mode == "auto" or cbt2_auto.is_cbt_server) and not tutorial
                        and tutorial_quest_active and not tutorial_confirmation_sent)
                )
                else (2.0 if settled_loop else 1.0)
            )
            if quest and bot.session.connected:
                loop_delay = min(loop_delay, 0.1)
            if next_chat_wait is not None:
                loop_delay = min(loop_delay, next_chat_wait)
            if handle is not None:
                handle.wait_loop(loop_delay)
            elif stop_event is not None:
                stop_event.wait(loop_delay)
            else:
                time.sleep(loop_delay)
        report("stopped", force_disk=True)
        return 0
    except Exception as exc:
        record_failure("error", "worker", type(exc).__name__)
        report("error", force_disk=True)
        return 1
    finally:
        try:
            if bot is not None:
                bot.close()
        finally:
            if map_recorder is not None:
                map_recorder.close()


if __name__ == "__main__":

    tutorial_mode = sys.argv[3] if len(sys.argv) > 3 else "skip"
    sys.exit(worker(Path(sys.argv[1]), sys.argv[2], tutorial_mode in ("tutorial", "tutorial_test"),
                    tutorial_test=tutorial_mode == "tutorial_test", skip_prologue=tutorial_mode != "promo"))
