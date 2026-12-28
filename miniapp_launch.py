"""Разбор формы запуска. Все ограничения проверяются и на стороне бота."""

import re
from ipaddress import IPv4Address

import classic_rakbot as rakbot
from miniapp_http import PanelError


def server_address(value):
    try:
        addr = IPv4Address(value)
        if not addr.is_global or addr.is_reserved or addr.is_multicast:
            raise ValueError
        return str(addr)
    except ValueError:
        raise PanelError("Укажите публичный IPv4 игрового сервера.") from None


def valid_nick(nick):
    return isinstance(nick, str) and len(nick) <= 20 and bool(re.fullmatch(r"[A-Za-z]+_[A-Za-z]+", nick))


def parse_launch(data, limits):
    mode, count = data.get("mode"), data.get("count")
    if not isinstance(mode, str) or mode not in limits:
        raise PanelError("Выберите режим запуска.")
    if type(count) is not int or not 1 <= count <= limits[mode]:
        raise PanelError(f"Допустимое число ботов в этом режиме от 1 до {limits[mode]}.")
    endpoint = data.get("endpoint")
    if not isinstance(endpoint, str):
        raise PanelError("Укажите IP и порт сервера.")
    host, _, port = endpoint.strip().partition(":")
    ip = server_address(host.strip())
    if not re.fullmatch(r"[0-9]{1,5}", port.strip()) or not 1 <= int(port) <= 65535:
        raise PanelError("Укажите порт от 1 до 65535 после IP через двоеточие.")
    port = int(port)
    rows = data.get("accounts", [])
    if not isinstance(rows, list) or len(rows) != (0 if mode == "auto" else count):
        raise PanelError("Проверьте количество персонажей.")
    accounts, used = [], set()
    for i in range(count):
        if mode == "auto":
            nick = rakbot.random_nick(ip, port, used)
            password = None
        else:
            row = rows[i]
            if not isinstance(row, dict) or not valid_nick(row.get("nick")):
                raise PanelError(f"Бот №{i+1}. Нужен ник вида Name_Surname до 20 символов.")
            nick = row["nick"]
            if nick.casefold() in used:
                raise PanelError(f"Бот №{i+1}. Этот ник уже выбран.")
            source = row.get("source")
            if source == "saved":
                if not rakbot.profile_path(ip, port, nick).is_file():
                    raise PanelError(f"Нет сохранённого пароля для {nick} на этом сервере.")
                password = None
            elif source == "new" and mode == "slava":
                password = "-"
            elif source == "password":
                password = row.get("password")
                if (not isinstance(password, str) or not password.strip() or len(password) > 128
                        or (mode == "slava" and password.strip() == "-")):
                    raise PanelError(f"Бот №{i+1}. Проверьте пароль или выберите регистрацию.")
                try:
                    password.encode("utf-8")
                except UnicodeError:
                    raise PanelError("Недопустимый символ в пароле.") from None
            else:
                raise PanelError(f"Бот №{i+1}. Выберите способ входа.")
        used.add(nick.casefold())
        accounts.append((nick, password))
    return accounts, ip, port, mode
