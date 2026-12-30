"""Дядя Слава рек: пост-сюжетная цепочка из архива rip_quest.

Функция вызывается из slava_worker.py сразу после подтверждённой выплаты
этапа 30 (сервер подтвердил 20 000 ₽), когда сессия сюжета уже закрыта.

Цепочка повторяет запуск из rip_quest/BlackRussia-Bypass/bot_gui.pyw:
relay (main.py) с конфигом relay.ini, затем RakSAMP-клиент с временным
RakSAMPClient.xml, затем команда /questchain в окно клиента.

relay и RakSAMP работают только на Windows: клиент управляется оконными
сообщениями WinAPI. На других системах функция возвращает причину пропуска
и ничего не запускает. Отключить шаг можно переменной RAKBOT_POST_STORY=0.
"""
import configparser
import ipaddress
import io
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1] / "rip_quest"
RELAY_DIR = ROOT / "BlackRussia-Bypass"
RELAY_MAIN = RELAY_DIR / "main.py"
CLIENT_DIR = ROOT / "RakSamp_plain"
CLIENT_EXE = CLIENT_DIR / "raksamp_plain_gui_v4.exe"
CLIENT_TEMPLATE = CLIENT_DIR / "RakSAMPClient.xml"

SWITCH_ENV = "RAKBOT_POST_STORY"
TIMEOUT_ENV = "RAKBOT_POST_STORY_TIMEOUT"
DEFAULT_TIMEOUT_SEC = 3600
CLIENT_WINDOW_WAIT_SEC = 30
LOGIN_WAIT_SEC = 60
QUEST_COMMAND = "/questchain"
NICK = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,23}\Z")
PROXY_ENV_KEYS = ("RAWT_PROXY_HOST", "RAWT_PROXY_PORT", "RAWT_PROXY_USER",
                  "RAWT_PROXY_PASSWORD", "RAWT_PROXY_REQUIRED")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def availability(platform=None):
    """Return (ok, reason). Pure check: no processes are started."""
    if os.environ.get(SWITCH_ENV, "1") == "0":
        return False, f"отключено переменной {SWITCH_ENV}=0"
    if (sys.platform if platform is None else platform) != "win32":
        return False, "relay и RakSAMP рассчитаны на Windows; на этом хосте цепочка пропущена"
    for path in (RELAY_MAIN, CLIENT_EXE, CLIENT_TEMPLATE):
        if not path.is_file():
            return False, f"не найден файл {path.name} в rip_quest/"
    return True, ""


def parse_proxy(address):
    """socks5://user:pass@host:port → dict, or None when no proxy is set."""
    if not address:
        return None
    parsed = urlsplit(address if "://" in address else "socks5://" + address)
    if parsed.scheme.lower() != "socks5" or not parsed.hostname or not parsed.port:
        raise ValueError("некорректный адрес SOCKS5")
    return {"host": parsed.hostname, "port": parsed.port,
            "user": parsed.username or "", "password": parsed.password or ""}


def validate(nick, password, host, port):
    if not NICK.fullmatch(nick or ""):
        raise ValueError("ник не подходит для RakSAMP: 3–24 латинских символа, цифры и _")
    if not password:
        raise ValueError("пароль аккаунта пуст")
    ipaddress.IPv4Address(host)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("порт сервера вне диапазона 1–65535")


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def relay_ini(*, port, host, server_port, proxy=None):
    """Текст relay.ini в том же виде, что пишет bot_gui.pyw."""
    cfg = configparser.ConfigParser()
    cfg["Bypass"] = {"listen_host": "127.0.0.1", "listen_port": str(port)}
    cfg["BlackRussia"] = {"host": host, "port": str(server_port)}
    if proxy:
        cfg["Proxy"] = {"host": proxy["host"], "port": str(proxy["port"]),
                        "user": proxy["user"], "password": proxy["password"]}
    cfg["Auth"] = {"auth_auto": "true", "reg_auto": "false"}
    cfg["Log"] = {"verbose": "false"}
    cfg["Relay"] = {"toggle_player_controllable": "true", "damage_ignore": "false"}
    out = io.StringIO()
    cfg.write(out)
    return out.getvalue()


def client_xml(folder, *, nick, port):
    """Пишет RakSAMPClient.xml из шаблона, подставляя ник и локальный порт relay."""
    tree = ET.parse(CLIENT_TEMPLATE)
    root = tree.getroot()
    root.set("console", "0")
    root.set("runmode", "2")
    root.set("autorun", "0")
    root.find("log").set("pickups", "1")
    node = root.find("server")
    node.set("nickname", nick)
    node.set("password", "")
    node.text = f"127.0.0.1:{port}"
    path = Path(folder) / "RakSAMPClient.xml"
    tree.write(path, encoding="utf-8", xml_declaration=True)
    return path


def relay_env(*, nick, password, proxy=None, base=None):
    """Окружение relay: логин, режим квестов после обучения и прокси только при необходимости."""
    env = dict(os.environ if base is None else base)
    if proxy is None and env.get("RAWT_PROXY_REQUIRED") != "1":
        for key in PROXY_ENV_KEYS:
            env.pop(key, None)
    elif proxy is not None:
        env.update(RAWT_PROXY_HOST=proxy["host"], RAWT_PROXY_PORT=str(proxy["port"]),
                   RAWT_PROXY_USER=proxy["user"], RAWT_PROXY_PASSWORD=proxy["password"],
                   RAWT_PROXY_REQUIRED="1")
    env.update(BRBYPASS_NICKNAME=nick, BRBYPASS_PASSWORD=password, BRBYPASS_TUTORIAL="0",
               RAWT_QUEST_PROBE="1", RAWT_BANK_AUTO="1", RAWT_QUEST_AUTO="1",
               PYTHONIOENCODING="utf-8")
    env.pop("RAWT_BANK_DESTINATION", None)
    return env


def _client_env(env):
    return {key: value for key, value in env.items() if key not in ("RAWT_PROXY_USER", "RAWT_PROXY_PASSWORD")}


def _timeout_sec():
    try:
        return max(60, int(os.environ.get(TIMEOUT_ENV, DEFAULT_TIMEOUT_SEC)))
    except ValueError:
        return DEFAULT_TIMEOUT_SEC


def _pump(process, log):
    for line in process.stdout:
        log(line.rstrip("\r\n"))


def _stop(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def _client_window(pid):
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetDlgItem.restype = wintypes.HWND

    def check(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.GetDlgItem(hwnd, 102):
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(callback_type(check), 0)
    return found[0] if found else None


def _send_native(hwnd, command):
    """Текст команды в поле ввода RakSAMP (ID 102) и нажатие Enter — как в bot_gui.pyw."""
    import ctypes
    from ctypes import wintypes
    raw = command.encode("cp1251")
    if not 1 <= len(raw) <= 250 or b"\n" in raw or b"\r" in raw:
        raise ValueError("Команда должна занимать от 1 до 250 байт и одну строку")
    user32 = ctypes.windll.user32
    send = user32.SendMessageTimeoutW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                     wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    send.restype = wintypes.LPARAM
    edit = user32.GetDlgItem(hwnd, 102)
    if not edit:
        raise RuntimeError("Окно ввода RakSAMP ещё не готово")
    buffer = ctypes.create_unicode_buffer(command)
    result = ctypes.c_size_t()
    if not send(edit, 0x000C, 0, ctypes.addressof(buffer), 0x0002, 1000, ctypes.byref(result)):
        raise RuntimeError("Окно RakSAMP не отвечает на ввод")
    if not send(hwnd, 0x0111, 2, 0, 0x0002, 1000, ctypes.byref(result)):
        raise RuntimeError("Окно RakSAMP не отвечает на отправку")


def dyadya_slava_rek(*, nick, password, host, port, proxy=None, log=print, platform=None):
    """Запускает пост-сюжетную цепочку после этапа 30. Возвращает словарь со статусом.

    status: skipped | relay_exited | client_closed | window_missing | timeout | error
    """
    ok, reason = availability(platform)
    if not ok:
        log(f"[POST] дядя Слава рек: пропущено — {reason}")
        return {"status": "skipped", "reason": reason}
    try:
        validate(nick, password, host, port)
    except ValueError as exc:
        log(f"[POST] дядя Слава рек: не запущено — {exc}")
        return {"status": "error", "reason": str(exc)}

    deadline = time.monotonic() + _timeout_sec()
    proxy_config = parse_proxy(proxy) if isinstance(proxy, str) else proxy
    relay = client = None
    status = "error"
    with tempfile.TemporaryDirectory(prefix="rakbot-post-story-") as name:
        folder = Path(name)
        local_port = free_udp_port()
        (folder / "relay.ini").write_text(
            relay_ini(port=local_port, host=host, server_port=port, proxy=proxy_config), encoding="utf-8")
        client_xml(folder, nick=nick, port=local_port)
        env = relay_env(nick=nick, password=password, proxy=proxy_config)
        try:
            log(f"[POST] дядя Слава рек: запуск relay для {nick} → {host}:{port}")
            relay = subprocess.Popen(
                [sys.executable, "-u", str(RELAY_MAIN), "--config", str(folder / "relay.ini")],
                cwd=RELAY_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW)
            threading.Thread(target=_pump, args=(relay, log), daemon=True).start()
            time.sleep(0.5)
            client = subprocess.Popen([str(CLIENT_EXE)], cwd=folder, env=_client_env(env),
                                      creationflags=CREATE_NO_WINDOW)
            hwnd = None
            wait_until = min(deadline, time.monotonic() + CLIENT_WINDOW_WAIT_SEC)
            while hwnd is None and time.monotonic() < wait_until:
                if relay.poll() is not None or client.poll() is not None:
                    break
                hwnd = _client_window(client.pid)
                if hwnd is None:
                    time.sleep(0.5)
            if hwnd is None:
                status = "window_missing"
                log("[POST] окно RakSAMP не найдено")
                return {"status": status}
            time.sleep(LOGIN_WAIT_SEC)
            _send_native(hwnd, QUEST_COMMAND)
            log(f"[POST] отправлено {QUEST_COMMAND}")
            while time.monotonic() < deadline:
                if relay.poll() is not None:
                    status = "relay_exited"
                    break
                if client.poll() is not None:
                    status = "client_closed"
                    break
                time.sleep(1.0)
            else:
                status = "timeout"
            return {"status": status}
        except Exception as exc:
            log(f"[POST] дядя Слава рек: ошибка {type(exc).__name__}")
            return {"status": "error", "reason": type(exc).__name__}
        finally:
            _stop(client)
            _stop(relay)
            log(f"[POST] дядя Слава рек: завершено, статус {status}")
