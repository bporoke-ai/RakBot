"""План запуска. У каждого персонажа свой адрес, даже внутри одной очереди."""
from dataclasses import dataclass, field
from ipaddress import IPv4Address
import json

import classic_rakbot as rakbot
from miniapp_http import PanelError
from miniapp_launch import server_address, valid_nick


PAIR_COUNT = 10
PAIR_TOTAL = PAIR_COUNT * 2


@dataclass(frozen=True)
class LaunchTarget:
    ip: str
    port: int
    nick: str
    password: str | None = field(default=None, repr=False)

    @property
    def endpoint(self):
        return f"{self.ip}:{self.port}"


def read_account(path):
    """Validate the profile and return only the four account fields."""
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        account = json.loads(path.read_text(encoding="utf-8"))
        ip, port, nick = account["ip"], account["port"], account["nick"]
        if (not isinstance(ip, str) or server_address(ip) != ip
                or type(port) is not int or not 1 <= port <= 65535 or not valid_nick(nick)
                or not isinstance(account["password"], str) or not account["password"].strip()
                or path != rakbot.profile_path(ip, port, nick)):
            return None
        return {"ip": ip, "port": port, "nick": nick, "password": account["password"]}
    except (OSError, KeyError, TypeError, ValueError, RecursionError, PanelError):
        return None


def saved_target(path):
    """Keep passwords out of the launch plan and its preview."""
    account = read_account(path)
    if account is not None:
        return LaunchTarget(account["ip"], account["port"], account["nick"])
    return None


def saved_pairs():
    groups = {}
    for path in sorted((rakbot.DATA / "profiles").glob("*/account.json")):
        target = saved_target(path)
        if target is not None:
            group = groups.setdefault((IPv4Address(target.ip), target.port), {})
            group.setdefault(target.nick.casefold(), target)

    targets = []
    for _, group in sorted(groups.items()):
        if len(group) < 2:
            continue
        targets.extend(group[key] for key in sorted(group)[:2])
        if len(targets) == PAIR_TOTAL:
            return targets
    raise PanelError(
        f"Найдено серверов с парой аккаунтов — {len(targets) // 2} из {PAIR_COUNT}. "
        "Для каждого сервера сохраните два разных персонажа через «Дядя Слава · вручную». "
        "Запуск не начат."
    )


def pair_preview(targets):
    return [{"endpoint": first.endpoint, "nicks": [first.nick, second.nick]}
            for first, second in zip(targets[::2], targets[1::2])]
