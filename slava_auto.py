"""Подбор сервера и проверка ответов до регистрации нового персонажа."""
import json
import re

from miniapp_http import PanelError

SERVERS_URL = "https://api.blackrussia.online/client/servers.json"
MAX_ATTEMPTS = 3
# «Дядя Слава 3»: случайный пул серверов, на каждый — по пять ботов.
# Адреса того же пула используются для перехода при очереди на сервере.
RANDOM_SERVER_COUNT = 10
RANDOM_BOTS_PER_SERVER = 5
RANDOM_TOTAL = RANDOM_SERVER_COUNT * RANDOM_BOTS_PER_SERVER


def random_password():
    """Случайный пароль из шести цифр, включая ведущие нули."""
    import secrets

    return f"{secrets.randbelow(1_000_000):06d}"


def random_servers(servers, count=RANDOM_SERVER_COUNT, *, rng=None):
    """Случайная выборка без повторений; меньше count, если серверов мало."""
    import secrets

    pool = list(dict.fromkeys(servers))
    pick = (rng or secrets.SystemRandom()).sample
    return pick(pool, min(count, len(pool)))


def _number(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]{1,9}", str(value)):
        raise ValueError
    return int(value)


def available_servers(rows):
    from ipaddress import IPv4Address

    if not isinstance(rows, list):
        raise PanelError("Список серверов имеет неизвестный формат.", 502)
    slots = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("ip"), str):
            continue
        try:
            ip = IPv4Address(row["ip"])
            port = _number(row.get("port"))
            online = _number(row.get("online"))
            capacity = _number(row.get("maxonline"))
            queue = _number(row.get("queue", 0))
        except ValueError:
            continue
        if not ip.is_global or ip.is_multicast or ip.is_reserved or not 1 <= port <= 65535:
            continue
        if queue or row.get("status", "") not in ("", "online") or not 0 < online < capacity:
            continue
        slots[str(ip), port] = capacity - online
    if not slots:
        raise PanelError("Нет доступных серверов со свободными местами. Повторите запуск позже.", 503)
    return sorted(slots, key=slots.get, reverse=True)


async def fetch_servers():
    # asyncio and aiohttp are only needed for this network call, which runs in
    # the control process. Workers use RegistrationGate and must not pay for
    # the asyncio/logging/ssl bundle at import time.
    import asyncio

    import aiohttp

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            async with session.get(SERVERS_URL, allow_redirects=False) as response:
                if response.status != 200:
                    raise PanelError("Список серверов временно недоступен.", 502)
                body = bytearray()
                async for chunk in response.content.iter_chunked(32768):
                    body.extend(chunk)
                    if len(body) > 1024 * 1024:
                        raise PanelError("Слишком большой ответ со списком серверов.", 502)
        return available_servers(json.loads(body))
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, RecursionError):
        raise PanelError("Не удалось загрузить список серверов. Попробуйте позже.", 502) from None


def queue_notice(message):
    text = re.sub(r"\{[0-9a-f]{6,8}\}", "", str(message or "").casefold())
    if any(s in text for s in ("без очереди", "очереди нет", "no queue", "left the queue")):
        return False
    if re.search(r"\b(?:очередь|queue)\s*[:№#-]?\s*[1-9]\d*\b", text):
        return True
    return any(s in text for s in (
        "в очереди", "в очередь", "ожидайте своей очереди", "очередь на вход", "сервер заполнен",
        "нет свободных слотов", "in queue", "in the queue", "queue position",
        "server full", "server is full", "no free slots", "no free incoming connections",
    ))


class RegistrationGate:
    """Called under the worker lock. Never switch after registration may have started."""

    __slots__ = ("rejection", "started", "submitted", "world_events")

    def __init__(self):
        self.started = False
        self.rejection = None
        self.submitted = False
        self.world_events = set()

    def reject(self, reason):
        if not self.started and not self.rejection:
            self.rejection = reason

    def observe(self, message):
        if not self.started and queue_notice(message):
            self.reject("server_queue")

    def allow_auth(self, payload):
        if self.rejection:
            return False
        if not isinstance(payload, dict) or ("o" in payload and type(payload["o"]) is not int):
            self.rejection = "registration_conflict"
            return False
        if payload.get("o") == 1:
            # Only an explicit registration offer can open the password step.
            # A login prompt after that point must also cancel any queued steps.
            kind = payload.get("r")
            if type(kind) is not int or kind != 0:
                taken = type(kind) is int and kind == 1 and not self.started
                self.rejection = "nickname_taken" if taken else "registration_conflict"
                return False
            if self.started:
                return False
            self.started = True
        return self.started

    def observe_game(self, event):
        # Record fresh world data from the moment registration opened. The
        # submitted flag is only polled/set asynchronously, so spawn and
        # position packets can legitimately arrive just before it flips;
        # discarding them left the gate waiting for a quest that the
        # still-closed intro cinematic was blocking.
        if self.started and not self.rejection:
            self.world_events.add(event)

    @property
    def confirmed(self):
        return self.submitted and not self.rejection and (
            "spawn" in self.world_events or "spawn_menu" in self.world_events
            or {"quest", "position"} <= self.world_events
        )
