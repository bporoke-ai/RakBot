"""Desktop controls for the existing BR relay and RakSAMP client."""

import configparser
import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import math
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

from PyQt6.QtCore import QPoint, QTimer
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QMainWindow, QMessageBox,
    QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)


BASE = Path(__file__).resolve().parent
CLIENT = BASE.parent / "RakSamp_plain" / "raksamp_plain_gui_v4.exe"
TEMPLATE = BASE.parent / "RakSamp_plain" / "RakSAMPClient.xml"
API = "https://api.blackrussia.online/client/servers.json?env=massTest-ru"
NICK = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,23}\Z")
COORDS = re.compile(r"X:\s*(-?\d+(?:\.\d+)?)\s+Y:\s*(-?\d+(?:\.\d+)?)\s+Z:\s*(-?\d+(?:\.\d+)?)")
TUTORIAL_GOAL = re.compile(r"\[TUTORIAL\] goal (\d+): (.+)")
CAR_ROUTE_POS = re.compile(r"\[TUTORIAL\] car route \d+/\d+ x=(-?\d+(?:\.\d+)?) y=(-?\d+(?:\.\d+)?) z=(-?\d+(?:\.\d+)?)")
BANK_TARGET = re.compile(r"\[QUEST\] выбран ближайший банк (\d+): .* xyz=\((-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\)")
BANK_POOL_PICKUP = re.compile(r"\[CREATEPICKUP\] ID: (\d+) \| Model: \d+ \| Type: \d+ \| X: (-?\d+(?:\.\d+)?) \| Y: (-?\d+(?:\.\d+)?) \| Z: (-?\d+(?:\.\d+)?)")
SHOP_POOL_PICKUP = re.compile(r"\[CREATEPICKUP\] ID: (\d+) \| Model: (\d+) \| Type: \d+ \| X: (-?\d+(?:\.\d+)?) \| Y: (-?\d+(?:\.\d+)?) \| Z: (-?\d+(?:\.\d+)?)")
PICKUP_DESTROY = re.compile(r"\[DESTROYPICKUP\] (\d+)")
QUEST_MARKER = re.compile(r"\[QUEST\] map icon=[01] xyz=\((-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\) type=85")
PARKING_MARKER = re.compile(r"\[QUEST\] map icon=[01] xyz=\((-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\) type=85")
# Пикапы и точки подтверждены телефонными логами; для остальных банков нужен отдельный лог.
BANK_PICKUPS = {
    3: ((1850.93, 2037.30, 16.40), 45, 63),
    5: ((-2113.00, 2167.77, 58.72), 66, 68),
}
BANK_INTERIOR = (2890.47, 2487.49, 1051.04)
BANK_EXIT = (2892.55, 2483.04, 1051.04)
QUEST_HELPERS = (
    (1815.84, 2509.75, 14.70),
    (2742.15, -2434.43, 21.78),
    (-2654.13, 1993.22, 10.00),
    (-2157.36, 1571.38, 9.88),
    (-2433.26, 187.37, 26.10),
    (845.07, 788.32, 13.48),
)
HELPER_OFFSETS = ((0, 0), (1, 0), (0, -1), (-1, 0), (0, 1),
                  (1, -1), (-1, -1), (-1, 1), (1, 1))
TUTORIAL_HELPER_POINTS = ((2743.3, -2432.9, 21.8), (2742.3, -2434.4, 21.8),
                          (2741.7, -2434.3, 21.8), (2743.3, -2434.7, 21.8))
# В телефонном логе вход у этого магазина одежды сработал через pickup 963, хотя RakSAMP его не показывает.
CLOTHES_STORE_FALLBACK = ((-2427.04, 1128.51, 10.87), (-2425.61, 1127.82, 10.86), 963)
# ponytail: fixed first-stage points; replace with live quest markers before extending to road routes.
TUTORIAL_TARGETS = {
    1: (2748.46, -2442.07, 21.81),  # дядя Слава
    2: (2744.19, -2429.08, 21.82),  # центр пикапа киоска
    3: (2748.46, -2442.07, 21.81),  # дядя Слава
    4: (2748.10, -2423.30, 21.84),  # центр пикапа парковки
    5: (2749.31, -2418.97, 21.70),  # дверь «Ласточки»
    8: (1547.19, 415.21, 1001.04),  # пикап аптечки внутри 24/7
    10: (1544.19, 416.38, 1001.04),  # выход из 24/7
    11: (2306.23, -1917.56, 21.84),  # дверь машины после выхода из магазина
    16: (2240.78, -1784.00, 21.76),  # покупка канистры у колонки
    17: (2241.56, -1796.54, 21.76),  # вход в магазин у заправки
    18: (1547.00, 414.24, 1001.04),  # телефон останавливался здесь перед открытием магазина
    19: (1544.19, 415.95, 1001.04),  # телефон дошёл сюда перед переносом наружу
    20: (2199.86, -1788.16, 21.79),  # автомобиль у заправки
    24: (540.41, 515.44, 1000.31),  # форма шахтёра, пикап 2049
    25: (558.06, 532.04, 998.69),  # путь к ленте с рудой
    26: (558.76, 530.67, 998.72),  # путь обратно к прорабу
    27: (520.75, 518.20, 1000.38),  # выход из шахты
    28: (2384.40, 1664.31, 13.42),  # автомобиль у шахты
}
TUTORIAL_PICKUP_TRIGGERS = {
    2: (2744.88, -2429.85),
    4: (2747.95, -2425.12),
}
UNCLE_TARGET = (2748.77, -2441.37, 21.81)
# ponytail: recorded Jam_Shut skip warp only; use live map waypoints for other warp locations.
UNCLE_FOOT_ROUTE = (
    (2768.82, -2007.02, 26.02), (2775.41, -2041.79, 23.26),
    (2780.19, -2086.84, 20.26), (2782.75, -2132.26, 18.91),
    (2783.58, -2178.20, 18.97), (2784.28, -2223.95, 18.84),
    (2783.47, -2268.72, 18.99), (2782.41, -2314.86, 19.25),
    (2779.53, -2359.84, 22.77), (2754.84, -2410.35, 21.84),
    UNCLE_TARGET,
)


def parse_servers(payload):
    if not isinstance(payload, list):
        raise ValueError("API вернул список в неизвестном формате")
    servers = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            host = str(item["ip"]).strip()
            port = int(item["port"])
            number = int(item["id"])
            if (not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host)
                    or ".." in host or not 1 <= port <= 65535):
                continue
            name = str(item["name"]).strip() or f"Сервер {number}"
        except (KeyError, TypeError, ValueError):
            continue
        servers.append({"id": number, "name": name, "host": host, "port": port})
    if not servers:
        raise ValueError("API не вернул ни одного доступного сервера")
    return servers


def read_servers():
    # Windows curl verifies TLS with the OS certificate store; this PC's Python store is stale.
    result = subprocess.run(
        ["curl.exe", "--noproxy", "*", "--fail", "--silent", "--show-error",
         "--max-time", "15", API], capture_output=True, timeout=18, check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return parse_servers(json.loads(result.stdout.decode("utf-8-sig")))


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def client_window(pid):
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


def send_native(hwnd, command):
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


def read_client_coords(hwnd):
    user32 = ctypes.windll.user32
    label = user32.GetDlgItem(hwnd, 100)
    if not label:
        return None
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = wintypes.LPARAM
    buffer = ctypes.create_unicode_buffer(512)
    result = ctypes.c_size_t()
    user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                           wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                                           ctypes.POINTER(ctypes.c_size_t)]
    user32.SendMessageTimeoutW.restype = wintypes.LPARAM
    if not user32.SendMessageTimeoutW(label, 0x000D, 512, ctypes.addressof(buffer),
                                      2, 100, ctypes.byref(result)):  # WM_GETTEXT
        return None
    match = COORDS.search(buffer.value)
    return match.groups() if match else None


class BotWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("RAWT Bot | Black Russia")
        self.resize(620, 760)
        self.setMinimumSize(560, 700)
        self.servers = []
        self.visible = []
        self.events = queue.Queue()
        self.relay = None
        self.client = None
        self.hwnd = None
        self.route_coords = None
        self.last_coords_at = time.monotonic()
        self.coords_missing_reported = False
        self.session = None
        self.log_offset = 0
        self.log_file = None
        self.log_path = None
        self.tutorial_stage = 0
        self.walk_target = None
        self.quest_walk_target = None
        self.last_quest_walk_tick = time.monotonic()
        self.bank_pickups = None
        self.bank_dynamic = False
        self.bank_entry_seen = False
        self.bank_exit_target = BANK_EXIT
        self.bank_phase = None
        self.bank_phase_at = 0.0
        self.bank_open_attempts = 0
        self.bank_pickup_attempts = 0
        self.bank_reward_pending = False
        self.bank_reward_retry = 0
        self.bank_helper_marker = None
        self.helper_resume_reward = False
        self.bank_done = False
        self.bank_destination = None
        self.transfer_finished = False
        self.next_quest_index = 0
        self.next_quest_due = 0.0
        self.next_quest_requested = False
        self.post_phase = None
        self.post_due = 0.0
        self.post_gps_attempts = 0
        self.post_next_load_at = 0.0
        self.post_retry_count = 0
        self.post_sale_retries = 0
        self.post_pickup = None
        self.post_parking_marker = None
        self.story_chain_started = False
        self.cash_spawn_logged = False
        self.next_shop = None
        self.next_shop_phase = None
        self.next_shop_marker = None
        self.next_shop_entry = None
        self.next_shop_pickups = {}
        self.pickup_pool = {}
        self.next_shop_action_at = 0.0
        self.next_shop_attempts = 0
        self.next_shop_gps_attempts = 0
        self.bank_scan_started = False
        self.bank_quest_due = 0.0
        self.bank_quest_requested = False
        self.bank_goal_active = False
        self.bank_confirm_due = 0.0
        self.bank_attempts = 0
        self.helper_reconnect_pending = False
        self.walk_points = []
        self.arrival_due = 0.0
        self.arrival_stage = 0
        self.pickup_sent_stage = 0
        self.parking_pickup_destroyed = False
        self.parking_pickup_id = None
        self.vehicle_entry_due = 0.0
        self.vehicle_entry_retry = 0
        self.shop_retry_due = 0.0
        self.shop_retry_count = 0
        self.shop_retry_phase = None
        self.last_coord_log = 0.0
        self.last_walk_tick = time.monotonic()
        self.walk_start_at = 0.0
        self.tutorial_mode_set = False
        self.walk_paused = False
        self.network_stalled = False
        self.waiting_for_start = False
        self.route_exit_pending = False
        self.uncle_call_done = False
        self.route_display_finished = False
        self.fuel_exit_pending = False
        self.fuel_call_answered = False
        self.mine_arrived = False
        self.build_ui()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(200)
        self.refresh_servers()

    def build_ui(self):
        outer = QWidget()
        self.setCentralWidget(outer)
        page = QVBoxLayout(outer)
        connection = QGroupBox("Подключение")
        page.addWidget(connection)
        form = QVBoxLayout(connection)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по номеру или названию")
        self.search.textChanged.connect(self.filter_servers)
        form.addWidget(self.search)
        self.server_list = QListWidget()
        self.server_list.setFixedHeight(150)
        form.addWidget(self.server_list)
        server_row = QHBoxLayout()
        form.addLayout(server_row)
        self.server_count = QLabel("Загрузка списка...")
        server_row.addWidget(self.server_count, 1)
        refresh = QPushButton("Обновить серверы")
        refresh.clicked.connect(self.refresh_servers)
        server_row.addWidget(refresh)
        fields = QFormLayout()
        form.addLayout(fields)
        self.nick = QLineEdit()
        self.session_nick = None
        fields.addRow("Ник:", self.nick)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        password_row = QHBoxLayout()
        password_row.addWidget(self.password, 1)
        self.show_password = QCheckBox("Показать")
        self.show_password.toggled.connect(lambda shown: self.password.setEchoMode(
            QLineEdit.EchoMode.Normal if shown else QLineEdit.EchoMode.Password))
        password_row.addWidget(self.show_password)
        fields.addRow("Пароль:", password_row)
        self.use_proxy = QCheckBox("Подключаться через SOCKS5")
        form.addWidget(self.use_proxy)
        self.proxy_box = QWidget()
        proxy_fields = QFormLayout(self.proxy_box)
        form.addWidget(self.proxy_box)
        self.proxy_box.hide()
        self.proxy_host = QLineEdit("193.7.197.228")
        self.proxy_port = QLineEdit("8000")
        self.proxy_user = QLineEdit()
        self.proxy_user.setPlaceholderText("Логин")
        self.proxy_password = QLineEdit()
        self.proxy_password.setPlaceholderText("Пароль")
        self.proxy_password.setEchoMode(QLineEdit.EchoMode.Password)
        address_row = QHBoxLayout()
        address_row.addWidget(self.proxy_host, 3)
        address_row.addWidget(self.proxy_port, 1)
        proxy_fields.addRow("Адрес и порт:", address_row)
        credentials_row = QHBoxLayout()
        credentials_row.addWidget(self.proxy_user)
        credentials_row.addWidget(self.proxy_password)
        proxy_fields.addRow("Доступ:", credentials_row)
        self.use_proxy.toggled.connect(self.proxy_box.setVisible)
        self.register = QCheckBox("Зарегистрировать новый аккаунт")
        form.addWidget(self.register)
        self.tutorial = QCheckBox("Автосюжет + задания")
        self.tutorial.setChecked(True)
        form.addWidget(self.tutorial)
        self.bank_mode = QPushButton("Автоквест банка: ВЫКЛ")
        self.bank_mode.setCheckable(True)
        self.bank_mode.toggled.connect(self.set_bank_mode)
        self.next_mode = QPushButton("Задания на готовом аккаунте: ВЫКЛ")
        self.next_mode.setCheckable(True)
        self.next_mode.toggled.connect(self.set_next_mode)
        self.tutorial.toggled.connect(lambda enabled: self.bank_mode.setChecked(False) if enabled else None)
        self.tutorial.toggled.connect(lambda enabled: self.next_mode.setChecked(False) if enabled else None)
        self.register.toggled.connect(lambda enabled: self.bank_mode.setChecked(False) if enabled else None)
        self.register.toggled.connect(lambda enabled: self.next_mode.setChecked(False) if enabled else None)
        form.addWidget(self.next_mode)
        buttons = QHBoxLayout()
        form.addLayout(buttons)
        start = QPushButton("Запустить")
        start.clicked.connect(self.start)
        buttons.addWidget(start)
        stop = QPushButton("Остановить")
        stop.clicked.connect(self.stop)
        buttons.addWidget(stop)

        state = QGroupBox("Состояние")
        page.addWidget(state)
        state_box = QVBoxLayout(state)
        self.status = QLabel("Не запущен")
        state_box.addWidget(self.status)
        self.mode_status = QLabel("Режим: АФК")
        state_box.addWidget(self.mode_status)
        self.coords = QLabel("Координаты: ожидание подключения")
        state_box.addWidget(self.coords)
        self.goal_status = QLabel("Обучение: ожидание")
        state_box.addWidget(self.goal_status)
        self.money_status = QLabel("Наличные: неизвестно")
        state_box.addWidget(self.money_status)

        controls = QGroupBox("Управление")
        page.addWidget(controls)
        control_box = QVBoxLayout(controls)
        chat_row = QHBoxLayout()
        control_box.addLayout(chat_row)
        self.pause_button = QPushButton("Пауза")
        self.pause_button.clicked.connect(
            lambda: self.send("/tutorial_resume" if self.walk_paused else "/tutorial_pause"))
        chat_row.addWidget(self.pause_button)
        self.chat = QLineEdit()
        self.chat.setPlaceholderText("Сообщение, /команда или !команда")
        self.chat.returnPressed.connect(self.send_chat)
        chat_row.addWidget(self.chat, 1)
        send = QPushButton("Отправить")
        send.clicked.connect(self.send_chat)
        chat_row.addWidget(send)
        events = QGroupBox("Журнал")
        page.addWidget(events, 1)
        event_box = QVBoxLayout(events)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1500)
        event_box.addWidget(self.log)

    def set_bank_mode(self, enabled):
        self.bank_mode.setText("Автоквест банка: ВКЛ" if enabled else "Автоквест банка: ВЫКЛ")
        if enabled:
            self.tutorial.setChecked(False)
            self.register.setChecked(False)
            self.next_mode.setChecked(False)

    def set_next_mode(self, enabled):
        self.next_mode.setText("Задания на готовом аккаунте: ВКЛ" if enabled else "Задания на готовом аккаунте: ВЫКЛ")
        if enabled:
            self.tutorial.setChecked(False)
            self.register.setChecked(False)
            self.bank_mode.setChecked(False)

    def bank_active(self):
        return self.bank_mode.isChecked() or (self.next_mode.isChecked() and not self.bank_done)

    def consider_shop_pickup(self, pickup_id, model, point):
        if not self.next_mode.isChecked() or not self.next_shop_marker:
            return
        distance = math.dist(point[:2], self.next_shop_marker[:2])
        if not ((model == 19132 and distance <= 0.75)
                or ((model == 1318 or pickup_id in (963, 959)) and distance <= 8)):
            return
        self.next_shop_pickups[pickup_id] = point
        if len(self.next_shop_pickups) == 1 and self.next_shop_phase in ("to_store", "at_store"):
            self.next_shop_entry = (pickup_id, point)
            self.quest_walk_target = point
            self.next_shop_phase = "to_pickup"
            self.write(f"[QUEST] вход магазина: пикап {pickup_id} в {point}")
        elif len(self.next_shop_pickups) > 1:
            self.quest_walk_target = None
            self.next_shop_phase = "ambiguous_pickup"
            self.write(f"[QUEST] у магазина несколько пикапов: {list(self.next_shop_pickups)}; автоматический вход остановлен")

    def consider_bank_pickup(self):
        if not self.bank_dynamic:
            return
        entering = self.bank_phase in ("to_entry", "entry_ready")
        if not entering and self.bank_phase not in ("bank_ready", "in_bank", "bank_dialog", "to_exit", "exit_ready"):
            return
        anchor = self.bank_pickups[0] if entering else BANK_EXIT
        nearby = [(pickup_id, point) for pickup_id, (model, point) in self.pickup_pool.items()
                  if model == 1318 and math.dist(point[:2], anchor[:2]) <= 12
                  and abs(point[2] - anchor[2]) <= 3]
        if nearby:
            pickup_id, point = min(nearby, key=lambda item: math.dist(item[1][:2], anchor[:2]))
            slot = 1 if entering else 2
            if self.bank_pickups[slot] == pickup_id:
                return
            self.bank_pickups = (point, pickup_id, self.bank_pickups[2]) if entering else (
                self.bank_pickups[0], self.bank_pickups[1], pickup_id)
            if entering:
                self.bank_entry_seen = True
                self.bank_phase = "to_entry"
                self.quest_walk_target = point
            else:
                self.bank_exit_target = point
                if self.bank_phase in ("to_exit", "exit_ready"):
                    self.bank_phase = "to_exit"
                    self.quest_walk_target = point
            self.last_quest_walk_tick = time.monotonic()
            self.write(f"[QUEST] пикап банка {pickup_id} найден у метки: {point}")

    def write(self, line):
        if "[TUTORIAL] repair purchase queued stage=18" in line:
            self.shop_retry_due = 0.0
            self.shop_retry_phase = None
        line = line.rstrip()
        if self.tutorial_stage == 4:
            sent = re.search(r"\[TUTORIAL\] pickup (\d+) sent stage=4", line)
            if sent:
                self.parking_pickup_id = int(sent.group(1))
            destroyed = PICKUP_DESTROY.search(line)
            if (destroyed and self.pickup_sent_stage == 4
                    and self.parking_pickup_id == int(destroyed.group(1))):
                self.parking_pickup_destroyed = True
        if self.log_file:
            self.log_file.write(f"{datetime.now().isoformat(timespec='milliseconds')} {line}\n")
        self.log.appendPlainText(line)
        if "You have been spawned" in line and not self.cash_spawn_logged:
            self.cash_spawn_logged = True
            self.write("[QUEST] наличные после спавна: неизвестно (сервер ещё не прислал UI127.rub)")
        if ("[TUTORIAL] обучение завершено: финальная награда получена" in line
                and self.tutorial.isChecked() and not self.story_chain_started and self.hwnd):
            self.story_chain_started = True
            self.goal_status.setText("Обучение завершено; ждём финальные уведомления")
            self.write("[QUEST] автосюжет завершён; ждём финальные уведомления перед помощником")
            QTimer.singleShot(20000, self.start_quests_after_tutorial)
        if ("[TUTORIAL] final exp notice sent stage=30" in line
                and self.story_chain_started and self.tutorial.isChecked()):
            QTimer.singleShot(1500, self.start_quests_after_tutorial)
        if "[QUEST] задание: подтверждение помощника 2/2" in line and self.bank_active():
            self.bank_confirm_due = time.monotonic() + 8.0
        if '[NET] BR silent:' in line:
            self.network_stalled = True
            self.write('[QUEST] сервер перестал отвечать; пеший маршрут приостановлен')
        elif '[NET] BR recovered:' in line:
            self.network_stalled = False
            self.last_quest_walk_tick = time.monotonic()
            self.last_walk_tick = self.last_quest_walk_tick
            self.write('[QUEST] связь восстановлена; продолжаем маршрут')
        if "[QUEST] наличные: " in line:
            self.money_status.setText(line[line.index("[QUEST] наличные: ") + 8:])
        elif "[QUEST] изменение наличных: " in line:
            self.money_status.setText("Наличные: неизвестно; " + line.split("[QUEST] изменение наличных: ", 1)[1])
        if "[QUEST] reward=" in line:
            self.write(f"[QUEST] баланс после задания: {self.money_status.text()} (последнее подтверждение)")
        if "[QUEST] цель: " in line:
            self.goal_status.setText(line[line.index("[QUEST] цель: ") + 8:])
        if "[QUEST] goal='Открыть счёт в банке'" in line and self.bank_active():
            self.bank_goal_active = True
            self.helper_resume_reward = False
            self.bank_quest_requested = True
            self.bank_quest_due = 0.0
            self.bank_confirm_due = 0.0
            if self.bank_phase in ("quest_helper_ready", "quest_helper_sent"):
                self.bank_phase = None
        if self.bank_phase == "in_bank" and "[NOTIFICATION] Вам недоступен ввод команд" in line:
            self.bank_phase = "bank_ready"
            self.bank_phase_at = time.monotonic()
            self.write("[QUEST] /bank отправлен до готовности интерьера; подождём и повторим")
        if self.bank_phase == "in_bank" and "[QUEST] банк: отправлен ответ этапа" in line:
            self.bank_phase = "bank_dialog"
        if "[QUEST] goal='Вернуться к Помощнику'" in line and self.bank_active():
            self.bank_reward_pending = True
            self.bank_reward_retry = 0
            self.bank_helper_marker = None
            self.bank_quest_requested = not self.helper_resume_reward
            self.bank_quest_due = time.monotonic() + 3.0 if self.helper_resume_reward else 0.0
            self.bank_scan_started = True
            if self.bank_phase is None:
                self.bank_phase = "await_helper_marker"
                self.bank_phase_at = time.monotonic()
        if self.bank_reward_pending and self.bank_phase in ("await_helper_marker", "to_helper"):
            marker = QUEST_MARKER.search(line)
            if marker:
                self.quest_walk_target = tuple(map(float, marker.groups()))
                self.bank_phase = "to_helper"
                self.bank_quest_due = 0.0
                self.helper_resume_reward = False
                self.last_quest_walk_tick = time.monotonic()
                self.write(f"[QUEST] идём к помощнику по свежей метке: {self.quest_walk_target}")
        if self.bank_reward_pending and "[QUEST] reward=" in line:
            self.bank_reward_pending = False
            self.helper_resume_reward = False
            self.bank_phase = None
            self.quest_walk_target = None
            self.bank_helper_marker = None
            if self.next_mode.isChecked() and not self.bank_done:
                self.write("[QUEST] банковское задание завершено, награда получена")
                self.bank_done = True
                self.next_quest_due = time.monotonic() + 1.5
            elif self.bank_mode.isChecked():
                self.write("[QUEST] банковское задание завершено, награда получена")
        if (self.next_mode.isChecked() and not self.bank_done
                and "[QUEST] already completed:" in line and "Банковские услуги" in line):
            self.bank_done = True
            self.bank_quest_requested = True
            self.next_quest_due = time.monotonic() + 1.5
            self.write("[QUEST] банк уже выполнен; переходим к одежде")
        if (self.next_mode.isChecked() and self.bank_done and self.next_quest_requested
                and ("[QUEST] already completed:" in line or "[QUEST] reward=" in line)):
            self.next_quest_index += 1
            self.next_quest_requested = False
            self.next_quest_due = time.monotonic() + 1.5 if self.next_quest_index < 2 else 0.0
            self.next_shop = self.next_shop_phase = None
            self.next_shop_marker = self.next_shop_entry = None
            self.next_shop_pickups.clear()
            self.quest_walk_target = None
            if self.next_quest_index == 2:
                self.write("[QUEST] банк, одежда и аксессуар завершены; награды получены")
                self.post_phase = "reward_due"
                self.post_due = time.monotonic() + 1.5
        if self.next_mode.isChecked() and "[POST] ready cars=" in line:
            self.post_phase = "gps_due"
            self.post_gps_attempts = 0
            self.post_retry_count = 0
            self.post_sale_retries = 0
            self.post_due = time.monotonic() + 0.5
            self.post_pickup = self.post_parking_marker = None
            self.write("[POST] ищем ближайшую парковку через GPS")
        if "[POST] " in line and ": оплата загрузки подтверждена" in line:
            self.post_next_load_at = time.monotonic() + 21.0
            if self.post_phase == "park_sent":
                self.post_due = time.monotonic() + 32.0
            self.write("[POST] следующий автомобиль: загрузка не раньше чем через 21 с")
        if "[POST] парковка: sell_wait -> sell_confirm" in line and self.post_phase == "park_sent":
            self.post_due = time.monotonic() + 32.0
        if ("[CMSG] | Вы продали личное транспортное средство: '" in line
                and self.post_phase == "park_sent" and self.hwnd):
            send_native(self.hwnd, "/postsale " + line.split("[CMSG] ", 1)[1])
        if "[POST] парковка: сервер просит подождать:" in line and self.post_phase == "park_sent":
            if self.post_retry_count < 3:
                self.post_retry_count += 1
                self.post_phase = "park_ready"
                self.post_due = time.monotonic() + 5.0
                self.write(f"[POST] повтор загрузки {self.post_retry_count}/3 через 5 с")
            else:
                self.post_phase = "error"
                self.write("[POST] сервер отказал в загрузке после трёх повторов; остановлено")
        if "[POST] продана " in line:
            self.post_phase = "collecting"
            self.post_due = 0.0
            self.quest_walk_target = None
        if getattr(self, "post_phase", None) == "gps_sent" and "[QUEST] выбран пункт" in line and "ближайшую парковку" in line:
            self.post_phase = "await_marker"
            self.post_due = time.monotonic() + 10.0
        if getattr(self, "post_phase", None) == "await_marker":
            marker = PARKING_MARKER.search(line)
            if marker:
                self.post_parking_marker = tuple(map(float, marker.groups()))
                self.quest_walk_target = self.post_parking_marker
                self.last_quest_walk_tick = time.monotonic()
                self.post_phase = "to_parking"
                self.post_due = time.monotonic() + 90.0
                self.write(f"[POST] идём к парковке по GPS: {self.post_parking_marker}")
        if "[POST] кейсы закончились, подходящий автомобиль не выпал" in line:
            self.post_phase = "no_car"
        if "[POST] все доступные машины проданы" in line:
            self.post_phase = "done" if not self.transfer_finished else self.post_phase
            self.quest_walk_target = None
            if self.client and self.next_mode.isChecked() and self.bank_destination and not self.transfer_finished:
                if self.bank_pickups:
                    self.post_phase = "bank_transfer"
                    self.bank_phase = "to_entry"
                    self.bank_pickup_attempts = 0
                    self.bank_entry_seen = False
                    self.quest_walk_target = self.bank_pickups[0]
                    self.last_quest_walk_tick = time.monotonic()
                    self.consider_bank_pickup()
                    self.write(f"[TRANSFER] идём к последнему банку: {self.quest_walk_target}")
                else:
                    self.write("[TRANSFER] error: неизвестно расположение банка")
            elif self.client and self.next_mode.isChecked():
                self.write("[POST] результат записан; завершаем сеанс до эвакуации с парковки")
                QTimer.singleShot(1000, self.stop)
        if "[TRANSFER] step=" in line and self.bank_phase == "in_bank":
            self.bank_phase = "transfer_dialog"
        if "[TRANSFER] success" in line or "[TRANSFER] skipped" in line or "[TRANSFER] error" in line:
            self.transfer_finished = True
            if "[TRANSFER] error" in line:
                self.post_phase = "error"
            if self.client:
                QTimer.singleShot(1000, self.stop)
        if "[POST]" in line and any(word in line for word in ("отклонил", "не найдена", "остановлено")):
            self.post_phase = "error"
        if self.next_mode.isChecked() and "[QUEST] goal='Отправиться в ближайший магазин одежды'" in line:
            self.next_shop = "одежда"
            self.next_shop_phase = "gps_due"
            self.next_shop_gps_attempts = 0
            self.next_quest_due = 0.0
            self.next_quest_requested = True
        if self.next_mode.isChecked() and "[QUEST] goal='Купить аксессуар в магазине аксессуаров'" in line:
            self.next_shop = "аксессуары"
            self.next_shop_phase = "gps_due"
            self.next_shop_gps_attempts = 0
            self.next_quest_due = 0.0
            self.next_quest_requested = True
        if self.next_mode.isChecked() and self.bank_done and "[QUEST] goal='Вернуться к Помощнику'" in line:
            self.next_shop_phase = "exit_due" if self.next_shop in ("одежда", "аксессуары") else None
            self.next_shop_attempts = 0
            self.next_shop_action_at = time.monotonic() + 0.8
            self.next_quest_due = 0.0
            self.next_quest_requested = True
            self.bank_reward_pending = True
            self.bank_phase = "await_helper_marker"
            self.bank_phase_at = time.monotonic()
        if (self.next_mode.isChecked() and
                ("подтверждаем покупку из окна сервера" in line or
                 "покупка подтверждена сервером" in line)):
            if self.next_shop_phase in ("buy_due", "accessory_selecting"):
                self.next_shop_phase = "purchase_confirmed"
        if (self.next_mode.isChecked() and self.next_shop_phase == "gps_sent"
                and "[QUEST] выбран пункт" in line and "ближайший магазин" in line):
            self.next_shop_phase = "await_marker"
            self.next_shop_action_at = time.monotonic() + 10.0
        if self.next_mode.isChecked() and self.next_shop_phase == "await_marker":
            marker = QUEST_MARKER.search(line)
            if marker:
                self.quest_walk_target = tuple(map(float, marker.groups()))
                self.next_shop_marker = self.quest_walk_target
                self.next_shop_phase = "to_store"
                self.last_quest_walk_tick = time.monotonic()
                self.write(f"[QUEST] идём к ближайшему магазину ({self.next_shop}): {self.quest_walk_target}")
                for pickup_id, (model, point) in tuple(self.pickup_pool.items()):
                    self.consider_shop_pickup(pickup_id, model, point)
        shop_pickup = SHOP_POOL_PICKUP.search(line)
        if shop_pickup:
            pickup_id, model = map(int, shop_pickup.groups()[:2])
            point = tuple(map(float, shop_pickup.groups()[2:]))
            self.pickup_pool[pickup_id] = (model, point)
            self.consider_shop_pickup(pickup_id, model, point)
            self.consider_bank_pickup()
        destroyed = PICKUP_DESTROY.search(line)
        if destroyed:
            self.pickup_pool.pop(int(destroyed.group(1)), None)
        bank = BANK_TARGET.search(line)
        if bank and self.bank_active() and self.hwnd:
            number = int(bank.group(1))
            marker = tuple(map(float, bank.groups()[1:]))
            self.bank_dynamic = number not in BANK_PICKUPS
            self.bank_pickups = BANK_PICKUPS.get(number, (marker, None, None))
            self.bank_entry_seen = False
            self.bank_exit_target = BANK_EXIT
            target = self.bank_pickups[0]
            current = read_client_coords(self.hwnd)
            if current:
                current = tuple(map(float, current))
                distance = math.dist(current[:2], target[:2])
                self.quest_walk_target = target
                self.bank_phase = "to_entry"
                self.bank_pickup_attempts = 0
                self.last_quest_walk_tick = time.monotonic()
                # ponytail: direct sync has no local collision; use road waypoints if server rejects this route.
                self.write(f"[QUEST] пешком к банку {number}: {distance:.1f} м, 12 м/с")
                self.consider_bank_pickup()
        pickup = BANK_POOL_PICKUP.search(line)
        if pickup and self.bank_pickups:
            pickup_id = int(pickup.group(1))
            point = tuple(map(float, pickup.groups()[1:]))
            if (pickup_id == self.bank_pickups[1] and self.bank_phase in ("to_entry", "entry_ready")
                    and math.dist(point[:2], self.bank_pickups[0][:2]) < 10):
                self.bank_pickups = (point, *self.bank_pickups[1:])
                self.bank_entry_seen = True
                self.bank_phase = "to_entry"
                self.quest_walk_target = point
                self.last_quest_walk_tick = time.monotonic()
                self.write(f"[QUEST] входной пикап {pickup_id} в пуле: {point}; идём к центру")
            elif (pickup_id == self.bank_pickups[2] and self.bank_phase in ("enter_sent", "bank_ready", "in_bank", "bank_dialog", "to_exit", "exit_ready")
                    and math.dist(point[:2], BANK_EXIT[:2]) < 10):
                self.bank_exit_target = point
                if self.bank_phase in ("to_exit", "exit_ready"):
                    self.bank_phase = "to_exit"
                    self.quest_walk_target = point
                    self.last_quest_walk_tick = time.monotonic()
                self.write(f"[QUEST] выходной пикап {pickup_id} в пуле: {point}")
        if self.bank_phase in ("in_bank", "bank_dialog") and "[QUEST] банк: отправлен ответ этапа" in line and "счет создан" in line:
            self.bank_phase = "to_exit"
            self.quest_walk_target = self.bank_exit_target
            self.last_quest_walk_tick = time.monotonic()
            self.consider_bank_pickup()
            self.write("[QUEST] счёт создан, идём к выходу из банка")
        route = CAR_ROUTE_POS.search(line)
        if route and not self.route_display_finished:
            self.route_coords = route.groups()
        if "[TUTORIAL] car route arrived at store" in line:
            self.route_coords = None
            self.route_exit_pending = time.monotonic() + 1.5
            self.route_display_finished = True
        if "[TUTORIAL] car route arrived at fuel exit" in line:
            self.route_coords = None
            self.route_display_finished = True
            self.fuel_exit_pending = True
        if "[TUTORIAL] car route arrived at mine" in line:
            self.route_coords = None
            self.route_display_finished = True
            self.mine_arrived = True
        if "[TUTORIAL] skip trip accepted" in line and self.tutorial_stage == 29:
            self.route_coords = None
        uncle_arrived = "[TUTORIAL] car route arrived at uncle" in line
        lost_car = "[TUTORIAL] car lost after skip" in line
        if ((uncle_arrived or lost_car) and self.tutorial_stage == 29
                and self.tutorial.isChecked() and self.hwnd):
            self.route_coords = None
            self.route_display_finished = True
            if not lost_car:
                send_native(self.hwnd, "!tutorial_exit 2752.45 -2419.43 21.71")
            route = UNCLE_FOOT_ROUTE if lost_car else (UNCLE_TARGET,)
            self.walk_target = route[0]
            self.walk_points = [*route[1:], (2742.06, -2445.18, 21.81)]
            self.last_walk_tick = time.monotonic()
            self.write("[TUTORIAL] машина пропала; идём рывками к дяде Славе" if lost_car
                       else "[TUTORIAL] вышли из машины; идём к дяде Славе")
        if "[TUTORIAL] styling interior entered" in line:
            self.route_coords = None
        if "[TUTORIAL] uncle call line sent stage=7" in line:
            self.uncle_call_done = True
            if self.route_exit_pending:
                self.route_exit_pending = max(self.route_exit_pending, time.monotonic() + 2.5)
        if "[TUTORIAL] uncle call answer sent stage=15" in line:
            self.fuel_call_answered = True
        if "[TUTORIAL] mine job accepted; walk to ore" in line and self.tutorial_stage == 24:
            self.walk_target = (541.71, 535.07, 998.69)
            self.walk_points = []
            self.last_walk_tick = time.monotonic()
        if (self.route_exit_pending and self.uncle_call_done
                and time.monotonic() >= self.route_exit_pending
                and self.tutorial.isChecked() and self.hwnd):
            self.route_exit_pending = False
            send_native(self.hwnd, "!tutorial_exit 2304.92 -1919.85 21.85")
            self.walk_target = (2310.62, -1911.43, 22.01)
            self.last_walk_tick = time.monotonic()
            self.write("[TUTORIAL] звонок завершён; вышли из машины и идём ко входу в магазин")
        if self.fuel_exit_pending and self.fuel_call_answered and self.tutorial.isChecked() and self.hwnd:
            self.fuel_exit_pending = False
            send_native(self.hwnd, "!tutorial_exit 2199.79 -1788.40 21.80")
            self.write("[TUTORIAL] вышли из машины у заправки; идём за канистрой")
        match = TUTORIAL_GOAL.search(line)
        if match and self.tutorial.isChecked():
            self.tutorial_stage = int(match.group(1))
            self.goal_status.setText(f"Обучение {self.tutorial_stage}: {match.group(2)}")
            target = TUTORIAL_TARGETS.get(self.tutorial_stage)
            trigger = TUTORIAL_PICKUP_TRIGGERS.get(self.tutorial_stage)
            self.walk_target = (*trigger, target[2]) if target and trigger else target
            self.walk_points = ({25: [(557.74, 516.77, 999.71)],
                                 26: [(541.00, 529.12, 999.33), (540.03, 517.11, 1000.35)]}
                                .get(self.tutorial_stage, []))
            self.walk_start_at = time.monotonic() + (3.0 if self.tutorial_stage in (8, 18)
                                                     else 0.8 if self.tutorial_stage == 19 else 0.0)
            self.arrival_due = 0.0
            self.pickup_sent_stage = 0
            self.parking_pickup_destroyed = False
            self.parking_pickup_id = None
            self.vehicle_entry_due = 0.0
            self.vehicle_entry_retry = 0
            self.shop_retry_due = 0.0
            self.shop_retry_count = 0
            self.shop_retry_phase = None
            self.waiting_for_start = False
            if self.tutorial_stage in (7, 12, 13, 15, 20, 28):
                self.route_display_finished = False
            if self.tutorial_stage == 15:
                self.fuel_exit_pending = False
                self.fuel_call_answered = False
            if self.tutorial_stage == 7:
                self.route_coords = None
                self.route_exit_pending = False
                self.uncle_call_done = False
                self.write("[TUTORIAL] едем по записанному маршруту; звонок обрабатывается автоматически")
            elif self.tutorial_stage in (12, 13, 15):
                self.write("[TUTORIAL] едем по записанному маршруту")
            elif self.tutorial_stage in (21, 22):
                self.write("[TUTORIAL] продолжаем поездку; звонки и пропуск обрабатываются автоматически")
            elif self.tutorial_stage == 28:
                self.write("[TUTORIAL] садимся в машину и едем обратно по записи")
            elif self.tutorial_stage == 29:
                self.write("[TUTORIAL] едем к дяде Славе; пропуск поездки и выход из машины автоматические")
            elif self.tutorial_stage == 30:
                self.write("[TUTORIAL] открываем подарок и завершаем обучение")
            elif self.tutorial_stage == 23:
                self.walk_target = None  # ждём окончания маршрута машины перед выходом
            elif self.tutorial_stage == 14:
                self.write("[TUTORIAL] заправляем автомобиль автоматически")
            elif self.tutorial_stage == 9:
                self.arrival_stage = 9
                self.arrival_due = time.monotonic() + 1.6
                self.write("[TUTORIAL] открываем инвентарь для аптечки")
            elif self.walk_target is None and self.tutorial_stage != 6:
                self.write("[TUTORIAL] ожидание: для этого этапа ещё нет управления транспортом/действием")
        if self.mine_arrived and self.tutorial_stage == 23 and self.tutorial.isChecked() and self.hwnd:
            self.mine_arrived = False
            send_native(self.hwnd, "!tutorial_exit 2384.94 1663.16 13.76")
            self.walk_target = (2378.85, 1677.68, 15.28)
            self.last_walk_tick = time.monotonic()
            self.write("[TUTORIAL] вышли из машины; идём ко входу в шахту")
        if "[AUTH] Server: registration_allowed" in line:
            self.status.setText("Нужна регистрация")
        elif "[AUTH] Server: auth_allowed" in line:
            self.status.setText("Ожидание авторизации")
        elif "[AUTH] Auth password confirmed" in line or "[TUTORIAL] goal " in line:
            self.status.setText("В игре")
            if "[AUTH] Auth password confirmed" in line and self.bank_active():
                self.bank_quest_due = time.monotonic() + 3.0
        elif "You have been spawned" in line and self.status.text() != "В игре":
            self.status.setText("Клиент запущен, ожидание авторизации")
        elif "Connected to BLACK RUSSIA" in line:
            self.status.setText("Подключён, ожидание спавна")

    def refresh_servers(self):
        self.server_count.setText("Загрузка списка...")
        def load():
            try:
                self.events.put(("servers", read_servers()))
            except Exception as exc:
                self.events.put(("error", f"Не удалось загрузить серверы: {exc}"))
        threading.Thread(target=load, daemon=True).start()

    def filter_servers(self):
        selected = self.selected_server()
        query = self.search.text().casefold().strip()
        self.visible = [s for s in self.servers if query in f"{s['id']} {s['name']}".casefold()]
        self.server_list.clear()
        for server in self.visible:
            self.server_list.addItem(f"{server['id']:>3}  {server['name']}")
        if selected:
            index = next((i for i, s in enumerate(self.visible) if s["id"] == selected["id"]), -1)
            self.server_list.setCurrentRow(index)
        else:
            self.server_list.setCurrentRow(-1)
        self.server_count.setText(f"Показано {len(self.visible)} из {len(self.servers)} серверов")

    def selected_server(self):
        index = self.server_list.currentRow()
        return self.visible[index] if 0 <= index < len(self.visible) else None

    def start(self):
        if self.client or self.relay:
            QMessageBox.information(self, "RAWT Bot", "Сеанс уже запущен")
            return
        self.helper_reconnect_pending = False
        self.last_coords_at = time.monotonic()
        self.coords_missing_reported = False
        server = self.selected_server()
        nick = self.nick.text().strip()
        password = self.password.text()
        if not server:
            QMessageBox.critical(self, "RAWT Bot", "Выберите сервер из списка")
            return
        if not NICK.fullmatch(nick):
            QMessageBox.critical(self, "RAWT Bot", "Ник: 3–24 латинских символа, цифры и _; первый символ — буква")
            return
        if not password:
            QMessageBox.critical(self, "RAWT Bot", "Введите пароль игрового аккаунта")
            return
        if self.use_proxy.isChecked() and (not self.proxy_host.text().strip()
                or not self.proxy_port.text().isdecimal()
                or not 1 <= int(self.proxy_port.text()) <= 65535
                or not self.proxy_user.text() or not self.proxy_password.text()):
            QMessageBox.critical(self, "RAWT Bot", "Укажите IP, порт, логин и пароль SOCKS5")
            return
        if not CLIENT.is_file() or not TEMPLATE.is_file():
            QMessageBox.critical(self, "RAWT Bot", "Не найдены RakSAMP.exe или шаблон настроек")
            return
        self.session_nick = nick
        try:
            if self.log_file is None:
                log_dir = BASE / "logs"
                log_dir.mkdir(exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                self.log_path = log_dir / f"tutorial_{stamp}_{server['id']}_{nick}.log"
                self.log_file = self.log_path.open("w", encoding="utf-8", buffering=1)
            self.write(f"Файл журнала: {self.log_path}")
            self.session = tempfile.TemporaryDirectory(prefix="rawt-bot-")
            folder = Path(self.session.name)
            port = free_port()
            tree = ET.parse(TEMPLATE)
            root = tree.getroot()
            root.set("console", "0")
            root.set("runmode", "2")
            root.set("autorun", "0")
            root.find("log").set("pickups", "1")
            node = root.find("server")
            node.set("nickname", nick)
            node.set("password", "")
            node.text = f"127.0.0.1:{port}"
            tree.write(folder / "RakSAMPClient.xml", encoding="utf-8", xml_declaration=True)
            cfg = configparser.ConfigParser()
            cfg["Bypass"] = {"listen_host": "127.0.0.1", "listen_port": str(port)}
            cfg["BlackRussia"] = {"host": server["host"], "port": str(server["port"])}
            if server.get("proxy_port"):
                cfg["Proxy"] = {"host": "127.0.0.1", "port": str(server["proxy_port"]),
                                "user": server.get("proxy_user", ""),
                                "password": server.get("proxy_password", "")}
            cfg["Auth"] = {"auth_auto": str(not getattr(self, "ban_check_only", False)
                                             or os.environ.get("RAWT_VERIFY_LOGIN") == "1").lower(),
                           "reg_auto": str(self.register.isChecked()).lower()}
            cfg["Log"] = {"verbose": "false"}
            cfg["Relay"] = {"toggle_player_controllable": "true", "damage_ignore": "false"}
            with (folder / "relay.ini").open("w", encoding="utf-8") as output:
                cfg.write(output)
            env = dict(os.environ)
            if not self.use_proxy.isChecked() and env.get("RAWT_PROXY_REQUIRED") != "1":
                for key in ("RAWT_PROXY_HOST", "RAWT_PROXY_PORT", "RAWT_PROXY_USER",
                            "RAWT_PROXY_PASSWORD", "RAWT_PROXY_REQUIRED"):
                    env.pop(key, None)
            if self.use_proxy.isChecked():
                env.update(RAWT_PROXY_HOST=self.proxy_host.text().strip(),
                           RAWT_PROXY_PORT=self.proxy_port.text(),
                           RAWT_PROXY_USER=self.proxy_user.text(),
                           RAWT_PROXY_PASSWORD=self.proxy_password.text(),
                           RAWT_PROXY_REQUIRED="1")
            env["BRBYPASS_NICKNAME"] = nick
            env["BRBYPASS_PASSWORD"] = password
            env["BRBYPASS_TUTORIAL"] = "1" if self.tutorial.isChecked() else "0"
            env["RAWT_QUEST_PROBE"] = "0" if (self.tutorial.isChecked() or
                getattr(self, "ban_check_only", False) or getattr(self, "afk_only", False)) else "1"
            env["RAWT_BANK_AUTO"] = "1" if self.bank_mode.isChecked() or self.next_mode.isChecked() else "0"
            env["RAWT_QUEST_AUTO"] = "1" if self.next_mode.isChecked() else "0"
            if self.bank_destination and not getattr(self, "ban_check_only", False):
                env["RAWT_BANK_DESTINATION"] = self.bank_destination
            else:
                env.pop("RAWT_BANK_DESTINATION", None)
            env["PYTHONIOENCODING"] = "utf-8"
            self.relay = subprocess.Popen(
                [sys.executable, "-u", str(BASE / "main.py"), "--config", str(folder / "relay.ini")],
                cwd=BASE, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
            )
            threading.Thread(target=self.read_relay, args=(self.relay,), daemon=True).start()
            for control in (self.bank_mode, self.next_mode, self.tutorial, self.register):
                control.setEnabled(False)
            self.use_proxy.setEnabled(False)
            self.proxy_box.setEnabled(False)
            self.nick.setEnabled(False)
            self.status.setText("Запуск ретранслятора...")
            self.mode_status.setText("Режим: АФК до авторизации")
            self.write(f"Запуск: {nick} → {server['name']} ({server['host']}:{server['port']})")
            self.write(f"Подключение: SOCKS5 {self.proxy_host.text()}:{self.proxy_port.text()}"
                       if self.use_proxy.isChecked() else "Подключение: напрямую")
            QTimer.singleShot(500, self.start_client)
        except Exception as exc:
            if self.log_file:
                self.log_file.write(f"Ошибка запуска: {exc!r}\n")
            self.stop()
            QMessageBox.critical(self, "RAWT Bot", f"Не удалось запустить: {exc}")

    def start_client(self):
        if not self.relay:
            return
        if self.relay.poll() is not None or not self.session:
            self.write("Ретранслятор завершился до запуска клиента")
            self.stop()
            return
        try:
            client_env = {key: value for key, value in os.environ.items()
                          if key not in ("RAWT_PROXY_USER", "RAWT_PROXY_PASSWORD")}
            self.client = subprocess.Popen([str(CLIENT)], cwd=self.session.name, env=client_env)
            self.status.setText("Подключение к серверу...")
        except Exception as exc:
            self.write(f"Ошибка запуска RakSAMP: {exc}")
            self.stop()

    def start_quests_after_tutorial(self):
        if (not self.story_chain_started or not self.client or not self.relay
                or not self.hwnd or not self.tutorial.isChecked()):
            return
        self.walk_target = self.quest_walk_target = self.route_coords = None
        self.walk_points.clear()
        self.arrival_due = 0.0
        send_native(self.hwnd, "/questchain")
        self.next_mode.setChecked(True)
        self.bank_quest_due = time.monotonic() + 3.0
        self.write("[QUEST] пробуем помощника после обучения без перезахода")

    def resume_after_helper_reconnect(self):
        if self.helper_reconnect_pending and not self.client and not self.relay:
            self.start()

    def reconnect_after_helper(self, reason, resume_reward=False):
        log_path = self.log_path
        continue_chain = self.story_chain_started
        self.write(f"[QUEST] {reason}; повторный вход через 25 с")
        self.stop()
        if log_path:
            self.log_path = log_path
            self.log_file = log_path.open("a", encoding="utf-8", buffering=1)
        if continue_chain:
            self.next_mode.setChecked(True)
        self.tutorial.setChecked(False)
        self.register.setChecked(False)
        self.helper_resume_reward = resume_reward
        self.helper_reconnect_pending = True
        QTimer.singleShot(25000, self.resume_after_helper_reconnect)

    def read_relay(self, process):
        for line in process.stdout:
            self.events.put(("log", (process, line)))

    def send_chat(self):
        text = self.chat.text().strip()
        if self.send(text):
            self.chat.clear()

    def send(self, command):
        if not command:
            return False
        if not self.client or self.client.poll() is not None:
            QMessageBox.critical(self, "RAWT Bot", "Сначала запустите и дождитесь клиента")
            return False
        self.hwnd = client_window(self.client.pid)
        if not self.hwnd:
            QMessageBox.critical(self, "RAWT Bot", "Окно RakSAMP ещё загружается")
            return False
        try:
            send_native(self.hwnd, command)
        except (UnicodeError, ValueError, RuntimeError) as exc:
            QMessageBox.critical(self, "RAWT Bot", str(exc))
            return False
        if command == "!runmode 3":
            self.mode_status.setText("Режим: синхронизация")
            self.write("Включена синхронизация персонажа (режим 3)")
        elif command == "!runmode 2":
            self.mode_status.setText("Режим: АФК")
            self.write("Включён неподвижный режим (режим 2)")
        elif command == "/tutorial_pause":
            self.walk_paused = True
            self.pause_button.setText("Продолжить")
            self.write("Обучение поставлено на паузу")
        elif command == "/tutorial_resume":
            self.walk_paused = False
            self.pause_button.setText("Пауза")
            self.write("Обучение продолжено")
        elif not command.startswith("!"):
            self.write("Вы: " + command)
        return True

    def poll(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "servers":
                    self.servers = value
                    self.filter_servers()
                elif kind == "error":
                    self.server_count.setText("Ошибка загрузки API")
                    self.write(value)
                elif kind == "log" and value[0] is self.relay:
                    self.write(value[1])
        except queue.Empty:
            pass
        if self.client and self.client.poll() is None:
            coords = None
            if not self.hwnd:
                self.hwnd = client_window(self.client.pid)
            if self.hwnd:
                if (not self.tutorial.isChecked() and not self.tutorial_mode_set
                        and self.status.text() == "В игре"):
                    send_native(self.hwnd, "!runmode 3")
                    self.tutorial_mode_set = True
                    self.mode_status.setText("Режим: синхронизация")
                    self.write("[QUEST] синхронизация включена после авторизации")
                if self.bank_goal_active and not self.bank_scan_started and self.status.text() == "В игре":
                    self.bank_scan_started = True
                    send_native(self.hwnd, "/gpsbankready")
                    self.write("[QUEST] сравниваем расстояние до всех банков")
                if (self.bank_quest_due and time.monotonic() >= self.bank_quest_due
                        and not self.bank_quest_requested and self.status.text() == "В игре"):
                    coords = read_client_coords(self.hwnd)
                    if coords and self.bank_phase != "to_quest_helper":
                        position = tuple(map(float, coords))
                        if (all(math.isfinite(v) and abs(v) < 10000 for v in position)
                                and (abs(position[0]) >= 1 or abs(position[1]) >= 1)
                                and abs(position[2]) < 1000):
                            self.quest_walk_target = (TUTORIAL_HELPER_POINTS[0] if self.story_chain_started
                                                      and not self.helper_resume_reward else min(
                                                          QUEST_HELPERS, key=lambda p: math.dist(position[:2], p[:2])))
                            if self.helper_resume_reward:
                                self.bank_reward_pending = True
                                self.bank_phase = "to_helper"
                                self.helper_resume_reward = False
                            else:
                                self.bank_phase = "to_quest_helper"
                            self.bank_helper_marker = self.quest_walk_target
                            self.bank_quest_due = 0.0
                            self.last_quest_walk_tick = time.monotonic()
                            self.write(f"[QUEST] идём к помощнику: {self.quest_walk_target}")
                if (self.bank_phase == "quest_helper_ready" and not self.bank_quest_requested
                        and time.monotonic() - self.bank_phase_at >= 1.5):
                    self.bank_quest_requested = True
                    self.bank_attempts += 1
                    self.bank_phase = "quest_helper_sent"
                    self.bank_confirm_due = time.monotonic() + 10.0
                    send_native(self.hwnd, "/questbank")
                    self.write("[QUEST] нажата кнопка помощника; ждём меню заданий")
                if (self.bank_confirm_due and time.monotonic() >= self.bank_confirm_due
                        and not self.bank_goal_active):
                    self.bank_confirm_due = 0.0
                    points = TUTORIAL_HELPER_POINTS if self.story_chain_started else None
                    if self.bank_attempts < (len(points) if points else len(HELPER_OFFSETS)) and self.bank_helper_marker:
                        if points:
                            self.quest_walk_target = points[self.bank_attempts]
                        else:
                            dx, dy = HELPER_OFFSETS[self.bank_attempts]
                            base = self.bank_helper_marker
                            self.quest_walk_target = (base[0] + dx, base[1] + dy, base[2])
                        self.bank_quest_requested = False
                        self.bank_phase = "to_quest_helper"
                        self.last_quest_walk_tick = time.monotonic()
                        self.write(f"[QUEST] помощник не ответил; следующая точка "
                                   f"{self.bank_attempts + 1}/{len(points) if points else len(HELPER_OFFSETS)}: "
                                   f"{self.quest_walk_target}")
                    else:
                        self.reconnect_after_helper("меню заданий не открылось после обхода помощника")
                        return
                if (self.next_mode.isChecked() and self.next_quest_due
                        and time.monotonic() >= self.next_quest_due
                        and not self.next_quest_requested and self.status.text() == "В игре"):
                    commands = ("/questskin", "/questshop")
                    self.next_quest_due = 0.0
                    if self.next_quest_index < len(commands):
                        self.next_quest_requested = True
                        command = commands[self.next_quest_index]
                        send_native(self.hwnd, command)
                        self.write(f"[QUEST] запускаем следующий квест: {command}")
                    else:
                        self.write("[QUEST] список начальных заданий закончен")
                if self.post_phase == "reward_due" and time.monotonic() >= self.post_due:
                    send_native(self.hwnd, "/rewardauto")
                    self.post_phase = "collecting"
                    self.write("[POST] забираем награды и открываем кейсы по ответам сервера")
                if self.next_shop_phase == "gps_due" and self.status.text() == "В игре":
                    send_native(self.hwnd, f"/gpsnearest {self.next_shop}")
                    self.next_shop_phase = "gps_sent"
                    self.next_shop_gps_attempts += 1
                    self.next_shop_action_at = time.monotonic() + 10.0
                    self.write(f"[QUEST] ищем ближайший магазин: {self.next_shop}")
                now = time.monotonic()
                if self.post_phase == "gps_due" and now >= self.post_due:
                    send_native(self.hwnd, "/gpsnearest парковка")
                    self.post_phase = "gps_sent"
                    self.post_gps_attempts += 1
                    self.post_due = now + 10.0
                elif self.post_phase in ("gps_sent", "await_marker") and now >= self.post_due:
                    if self.post_gps_attempts < 2:
                        self.post_phase = "gps_due"
                        self.post_due = now + 2.0
                        self.write("[POST] GPS парковки не ответил; повторяем запрос один раз")
                    else:
                        self.post_phase = "error"
                        self.write("[POST] GPS не прислал метку ближайшей парковки после повтора; остановлено")
                if self.next_shop_phase in ("gps_sent", "await_marker") and now >= self.next_shop_action_at:
                    if self.next_shop_gps_attempts < 2:
                        self.next_shop_phase = "gps_due"
                        self.write("[QUEST] GPS магазина не ответил; повторяем запрос один раз")
                    else:
                        self.next_shop_phase = "gps_failed"
                        self.write("[QUEST] GPS магазина не ответил после повтора; остановлено")
                coords = self.route_coords or read_client_coords(self.hwnd)
                if coords:
                    self.last_coords_at = time.monotonic()
                    self.coords_missing_reported = False
                    label = "Координаты маршрута (сервер)" if self.route_coords else "Координаты"
                    self.coords.setText("{}: X {}   Y {}   Z {}".format(label, *coords))
                    now = time.monotonic()
                    position = tuple(map(float, coords))
                    if (self.tutorial_stage in (18, 19) and self.shop_retry_due and now >= self.shop_retry_due
                            and not self.walk_paused and not self.network_stalled):
                        self.shop_retry_due = 0.0
                        if self.shop_retry_count >= 3:
                            self.write(f"[TUTORIAL] этап {self.tutorial_stage} не подтвердился после трёх повторных подходов")
                        else:
                            self.shop_retry_count += 1
                            self.shop_retry_phase = "away"
                            self.walk_target = ((1545.65, 416.50, 1001.04) if self.tutorial_stage == 18
                                                else TUTORIAL_TARGETS[18])
                            self.last_walk_tick = now
                            self.write(f"[TUTORIAL] этап {self.tutorial_stage} не подтвердился; "
                                       f"повторный подход {self.shop_retry_count}/3")
                    if self.post_phase == "find_pickup" and now >= self.post_due:
                        candidates = [(math.dist(self.post_parking_marker[:2], point[:2]), pickup_id, point)
                                      for pickup_id, (model, point) in self.pickup_pool.items()
                                      if model == 19131 and abs(self.post_parking_marker[2] - point[2]) < 6]
                        if candidates:
                            distance, pickup_id, point = min(candidates)
                            if distance <= 35:
                                self.post_pickup = pickup_id
                                self.quest_walk_target = point
                                self.last_quest_walk_tick = now
                                self.post_phase = "to_pickup"
                                self.write(f"[POST] идём к пикапу {pickup_id} у GPS-парковки: {distance:.1f} м")
                            else:
                                self.post_due = now + 2.0
                        else:
                            self.post_due = now + 2.0
                    elif self.post_phase == "park_ready" and now >= self.post_due:
                        send_native(self.hwnd, f"/parkload {self.post_pickup}")
                        self.post_phase = "park_sent"
                        self.post_due = now + 32.0
                        self.write(f"[POST] открываем парковку через пикап {self.post_pickup}")
                    if self.next_shop_phase == "at_store" and now - self.next_shop_action_at >= 5:
                        marker, point, pickup_id = CLOTHES_STORE_FALLBACK
                        if self.next_shop == "одежда" and math.dist(self.next_shop_marker[:2], marker[:2]) < 3:
                            self.next_shop_entry = (pickup_id, point)
                            self.quest_walk_target = point
                            self.next_shop_phase = "to_pickup"
                            self.last_quest_walk_tick = now
                            self.write(f"[QUEST] магазин из телефонного лога: идём к пикапу {pickup_id} в {point}")
                        else:
                            self.next_shop_phase = "pickup_missing"
                            self.write("[QUEST] входной пикап магазина отсутствует в пуле; автоматический вход остановлен")
                    if self.next_shop_phase == "entry_ready" and now - self.next_shop_action_at >= 0.8:
                        send_native(self.hwnd, f"!pickup {self.next_shop_entry[0]}")
                        self.next_shop_attempts += 1
                        self.next_shop_phase = "enter_sent"
                        self.next_shop_action_at = now
                        self.write(f"[QUEST] отправлен входной пикап магазина {self.next_shop_entry[0]}")
                    elif self.next_shop_phase == "enter_sent" and position[2] > 1000:
                        self.next_shop_phase = "buy_due"
                        self.next_shop_attempts = 0
                        self.next_shop_action_at = now + 0.8
                        self.write("[QUEST] вход в интерьер магазина подтверждён")
                    elif self.next_shop_phase == "enter_sent" and now - self.next_shop_action_at > 10:
                        if self.next_shop_attempts < 2:
                            self.next_shop_phase = "entry_ready"
                            self.next_shop_action_at = now - 0.8
                            self.write("[QUEST] магазин не подтвердил вход; повторяем пикап один раз")
                        else:
                            self.next_shop_phase = "entry_failed"
                            self.write("[QUEST] магазин не подтвердил вход после повтора; остановлено")
                    elif self.next_shop_phase == "buy_due" and now >= self.next_shop_action_at:
                        if self.next_shop_attempts < 8:
                            send_native(self.hwnd, "/questbuy")
                            self.next_shop_attempts += 1
                            self.next_shop_action_at = now + 1.5
                            if self.next_shop == "аксессуары":
                                self.next_shop_phase = "accessory_selecting"
                                self.next_shop_action_at = now + 10.0
                        else:
                            self.next_shop_phase = "purchase_failed"
                            self.write("[QUEST] покупка не подтвердилась; остановлено после 8 попыток")
                    elif self.next_shop_phase == "accessory_selecting" and now >= self.next_shop_action_at:
                        self.next_shop_phase = "purchase_failed"
                        self.write("[QUEST] покупка аксессуара не подтвердилась за 10 с")
                    elif self.next_shop_phase == "exit_due":
                        if position[2] < 1000:
                            self.next_shop_phase = None
                            self.write("[QUEST] выход из магазина подтверждён")
                        elif now >= self.next_shop_action_at and self.next_shop_attempts < 8:
                            send_native(self.hwnd, "/questexit")
                            self.next_shop_attempts += 1
                            self.next_shop_action_at = now + 1.5
                        elif self.next_shop_attempts >= 8:
                            self.next_shop_phase = "exit_failed"
                            self.write("[QUEST] выход из магазина не подтвердился; остановлено")
                    if self.bank_phase in ("entry_ready", "exit_ready") and now - self.bank_phase_at >= 0.8:
                        entering = self.bank_phase == "entry_ready"
                        target = self.bank_pickups[0] if entering else self.bank_exit_target
                        pickup_id = self.bank_pickups[1 if entering else 2]
                        if pickup_id is None:
                            if now - self.bank_phase_at > 10:
                                self.bank_phase = None
                                self.write("[QUEST] у ближайшего банка не найден однозначный пикап; остановлено")
                        elif entering and not self.bank_entry_seen:
                            if now - self.bank_phase_at > 10:
                                self.bank_entry_seen = True
                                self.write("[QUEST] входной пикап не виден в пуле; проверим подтверждённый ID у центра")
                        elif math.dist(position[:2], target[:2]) > 0.5 or abs(position[2] - target[2]) > 1.5:
                            self.bank_phase = "to_entry" if entering else "to_exit"
                            self.quest_walk_target = target
                            self.last_quest_walk_tick = now
                        else:
                            send_native(self.hwnd, f"!pickup {pickup_id}")
                            self.bank_pickup_attempts += 1
                            self.bank_phase = "enter_sent" if entering else "exit_sent"
                            self.bank_phase_at = now
                            self.write(f"[QUEST] отправлен пикап {pickup_id} из центра; ждём ответ сервера")
                    if self.bank_phase == "enter_sent":
                        if math.dist(position[:2], BANK_INTERIOR[:2]) < 10 and abs(position[2] - BANK_INTERIOR[2]) < 5:
                            self.bank_phase = "bank_ready"
                            self.bank_phase_at = now
                            self.bank_open_attempts = 0
                            self.bank_pickup_attempts = 0
                            self.write("[QUEST] вход подтверждён координатами интерьера; ждём готовности банка")
                        elif now - self.bank_phase_at > 10:
                            if self.bank_pickup_attempts < 2:
                                self.bank_phase = "entry_ready"
                                self.bank_phase_at = now - 0.8
                                self.write("[QUEST] вход в банк не подтвердился; повторяем пикап один раз")
                            else:
                                self.bank_phase = None
                                self.write("[QUEST] сервер не подтвердил вход в банк после повтора; остановлено")
                    elif self.bank_phase == "bank_ready" and now - self.bank_phase_at >= 1.5:
                        if self.bank_open_attempts < 2:
                            send_native(self.hwnd, "/bank")
                            self.bank_open_attempts += 1
                            self.bank_phase = "in_bank"
                            self.bank_phase_at = now
                            self.write(f"[QUEST] открываем /bank (попытка {self.bank_open_attempts}/2)")
                        else:
                            self.bank_phase = None
                            self.write("[QUEST] банк не разрешил открыть меню после двух попыток; остановлено")
                    elif self.bank_phase == "in_bank" and now - self.bank_phase_at > 4:
                        self.bank_phase = "bank_ready"
                        self.bank_phase_at = now
                        self.write("[QUEST] меню банка не пришло за 4 с; подождём и повторим")
                    elif self.bank_phase == "exit_sent":
                        if math.dist(position[:2], BANK_INTERIOR[:2]) > 50:
                            self.bank_phase = "await_helper_marker" if self.bank_reward_pending else None
                            self.bank_phase_at = now
                            self.write("[QUEST] выход из банка подтверждён переносом на улицу; ждём метку помощника")
                        elif now - self.bank_phase_at > 10:
                            if self.bank_pickup_attempts < 2:
                                self.bank_phase = "exit_ready"
                                self.bank_phase_at = now - 0.8
                                self.write("[QUEST] выход из банка не подтвердился; повторяем пикап один раз")
                            else:
                                self.bank_phase = None
                                self.write("[QUEST] сервер не подтвердил выход из банка после повтора; остановлено")
                    elif self.bank_phase == "helper_ready" and now - self.bank_phase_at >= 1.5:
                        send_native(self.hwnd, "/questhelper")
                        self.bank_phase = "reward_sent"
                        self.bank_phase_at = now
                        self.write("[QUEST] отправлено взаимодействие с помощником; ждём награду")
                    elif self.bank_phase == "reward_sent" and now - self.bank_phase_at > 10:
                        if self.bank_reward_retry + 1 < len(HELPER_OFFSETS) and self.bank_helper_marker:
                            marker = self.bank_helper_marker
                            dx, dy = HELPER_OFFSETS[self.bank_reward_retry + 1]
                            self.quest_walk_target = (marker[0] + dx, marker[1] + dy, marker[2])
                            self.bank_reward_retry += 1
                            self.bank_phase = "helper_retry"
                            self.bank_phase_at = now
                            self.last_quest_walk_tick = now
                            self.write(f"[QUEST] награда не пришла; следующая точка "
                                       f"{self.bank_reward_retry + 1}/{len(HELPER_OFFSETS)}: "
                                       f"{self.quest_walk_target}")
                        else:
                            self.reconnect_after_helper("награда не пришла после обхода помощника", True)
                            return
                    if now - self.last_coord_log >= 1.0:
                        self.write("[POSITION] stage={} x={} y={} z={}".format(self.tutorial_stage, *coords))
                        self.last_coord_log = now
                    if self.walk_target is not None:
                        self.advance_walk(tuple(map(float, coords)), now)
                    if self.quest_walk_target is not None:
                        self.advance_quest_walk(tuple(map(float, coords)), now)
                    if self.arrival_due and now >= self.arrival_due and not self.walk_paused:
                        self.arrival_due = 0.0
                        if self.arrival_stage == self.tutorial_stage:
                            action = {1: "/tutorial_interact", 3: "/tutorial_interact",
                                      29: "/tutorial_interact",
                                      5: "!enternear", 9: "/inv", 11: "!enternear",
                                      10: "/tutorial_pickup", 16: "/tutorial_pickup",
                                      17: "/tutorial_pickup", 18: "/tutorial_pickup",
                                      20: "!enternear", 28: "!enternear"}.get(self.tutorial_stage)
                            if action:
                                send_native(self.hwnd, action)
                                if self.tutorial_stage == 5:
                                    self.vehicle_entry_due = now + 7.0
                                self.write(f"[TUTORIAL] действие этапа {self.tutorial_stage}: {action}")
                    if (self.tutorial_stage == 5 and self.vehicle_entry_due
                            and now >= self.vehicle_entry_due and not self.walk_paused):
                        self.vehicle_entry_due = 0.0
                        if self.vehicle_entry_retry < 2:
                            self.vehicle_entry_retry += 1
                            send_native(self.hwnd, "!tutorial_exit 2749.31 -2418.97 21.70")
                            self.walk_target = ((2750.61, -2419.57, 21.70) if self.vehicle_entry_retry == 1
                                                else TUTORIAL_TARGETS[5])
                            self.walk_start_at = now + 1.5
                            self.last_walk_tick = now
                            self.write(f"[TUTORIAL] посадка не подтверждена; повтор "
                                       f"{self.vehicle_entry_retry}/2 у {self.walk_target}")
                        else:
                            self.write("[TUTORIAL] посадка не подтверждена после трёх попыток")
            log_path = Path(self.session.name) / "RakSAMPClient.log"
            if log_path.exists():
                with log_path.open("rb") as log:
                    log.seek(self.log_offset)
                    data = log.read(16384)
                    self.log_offset = log.tell()
                for line in data.decode("cp1251", errors="replace").splitlines():
                    self.write(line)
            if (not coords and not self.coords_missing_reported
                    and time.monotonic() - self.last_coords_at >= 10):
                self.coords_missing_reported = True
                valid = bool(self.hwnd and ctypes.windll.user32.IsWindow(self.hwnd))
                self.write(f"[HEALTH] координаты недоступны 10 с; окно={int(valid)}, "
                           f"клиент={self.client.poll()}, ретранслятор={self.relay.poll() if self.relay else None}")
            if self.post_phase == "park_sent" and time.monotonic() >= self.post_due:
                if not self.post_sale_retries and self.post_pickup:
                    self.post_sale_retries = 1
                    send_native(self.hwnd, f"/parkretry {self.post_pickup}")
                    self.post_due = time.monotonic() + 32.0
                    self.write("[POST] продажа не подтверждена; повторяем загрузку той же машины 1/1")
                else:
                    self.post_phase = "error"
                    self.write("[POST] парковка или продажа не подтвердилась после повторов; остановлено")
        if self.client and self.client.poll() is not None:
            self.write(f"RakSAMP завершился (код {self.client.returncode})")
            self.stop()
        elif self.relay and self.relay.poll() is not None:
            self.write(f"Ретранслятор завершился (код {self.relay.returncode})")
            self.stop()

    def advance_walk(self, position, now):
        target = self.walk_target
        dt = min(max(now - self.last_walk_tick, 0.0), 0.3)
        self.last_walk_tick = now
        if not target or not self.hwnd or self.walk_paused or self.network_stalled or now < self.walk_start_at:
            return
        if max(abs(position[0]), abs(position[1])) > 5000 or abs(position[2]) > 3000:
            return
        if abs(position[0]) < 1 and abs(position[1]) < 1:
            return
        distance = math.dist(position[:2], target[:2])
        if distance > 60:
            if not self.waiting_for_start:
                self.write(f"[TUTORIAL] ждём перенос на место обучения ({distance:.1f} м до цели)")
                self.waiting_for_start = True
            return
        self.waiting_for_start = False
        if not self.tutorial_mode_set:
            send_native(self.hwnd, "!runmode 3")
            self.tutorial_mode_set = True
            self.mode_status.setText("Режим: синхронизация")
        trigger = TUTORIAL_PICKUP_TRIGGERS.get(self.tutorial_stage)
        if getattr(self, "shop_retry_phase", None) == "away" and distance <= 0.15:
            self.shop_retry_phase = "back"
            self.pickup_sent_stage = 0
            self.walk_target = TUTORIAL_TARGETS[self.tutorial_stage]
            self.walk_start_at = now + 0.7
            self.write("[TUTORIAL] отошли от пикапа; снова подходим")
            return
        if self.tutorial_stage in (18, 19) and self.pickup_sent_stage != self.tutorial_stage and distance <= 1.5:
            send_native(self.hwnd, "/tutorial_pickup")
            self.pickup_sent_stage = self.tutorial_stage
            self.write(f"[TUTORIAL] пикап этапа {self.tutorial_stage} отправлен при подходе")
        if self.tutorial_stage == 24 and self.pickup_sent_stage != 24 and distance <= 1.5:
            send_native(self.hwnd, "/tutorial_pickup")
            self.pickup_sent_stage = 24
            self.write("[TUTORIAL] пикап формы 2049 отправлен при подходе")
        if trigger and self.pickup_sent_stage != self.tutorial_stage and distance <= 0.5:
            send_native(self.hwnd, "/tutorial_pickup")
            self.pickup_sent_stage = self.tutorial_stage
            self.walk_target = TUTORIAL_TARGETS[self.tutorial_stage]
            target = self.walk_target
            distance = math.dist(position[:2], target[:2])
            self.write(f"[TUTORIAL] пикап этапа {self.tutorial_stage} при подходе; идём к центру")
        if distance <= 0.15:
            if trigger and self.tutorial_stage == 4 and not self.parking_pickup_destroyed:
                return
            if self.tutorial_stage == 29 and self.walk_points and target == UNCLE_TARGET:
                send_native(self.hwnd, "/tutorial_interact")
                self.write("[TUTORIAL] взаимодействие с дядей Славой отправлено")
            if self.walk_points:
                self.walk_target = self.walk_points.pop(0)
                return
            self.walk_target = None
            if trigger:
                send_native(self.hwnd, "/tutorial_interact")
                self.write(f"[TUTORIAL] центр пикапа этапа {self.tutorial_stage} достигнут; взаимодействие отправлено")
                return
            self.arrival_stage = self.tutorial_stage
            self.arrival_due = now + (10.0 if self.tutorial_stage == 29 else 0.8)
            if self.tutorial_stage in (18, 19):
                self.shop_retry_due = now + 8.0
            self.write(f"[TUTORIAL] точка этапа {self.tutorial_stage} достигнута; ждём синхронизации")
            return
        ratio = min(1.0, 12.0 * dt / distance)
        next_pos = tuple(position[i] + (target[i] - position[i]) * ratio for i in range(3))
        for axis, value in zip("xyz", next_pos):
            send_native(self.hwnd, f"!pos {axis} {value:.4f}")

    def advance_quest_walk(self, position, now):
        dt = min(max(now - self.last_quest_walk_tick, 0.0), 0.3)
        self.last_quest_walk_tick = now
        if not self.hwnd or self.walk_paused or self.network_stalled or not self.quest_walk_target:
            return
        if self.bank_phase == "to_helper" and position[2] > 1000:
            return
        target = self.quest_walk_target
        distance = math.dist(position[:2], target[:2])
        if distance <= (0.25 if self.bank_phase in ("to_quest_helper", "to_entry", "to_exit", "helper_retry") or self.next_shop_phase == "to_pickup" else 0.7 if self.bank_phase == "to_helper" else 1.0):
            self.quest_walk_target = None
            if self.bank_phase == "to_quest_helper":
                self.bank_phase = "quest_helper_ready"
                self.bank_phase_at = now
                self.bank_helper_marker = self.bank_helper_marker or target
                self.write("[QUEST] подошли к помощнику; ждём синхронизации перед нажатием")
            elif self.bank_phase in ("to_entry", "to_exit") and self.bank_pickups:
                self.bank_phase = "entry_ready" if self.bank_phase == "to_entry" else "exit_ready"
                self.bank_phase_at = now
                self.write("[QUEST] центр пикапа достигнут; ждём синхронизации")
            elif self.bank_phase in ("to_helper", "helper_retry"):
                if self.bank_phase == "to_helper":
                    self.bank_helper_marker = target
                self.bank_phase = "helper_ready"
                self.bank_phase_at = now
                self.write("[QUEST] метка помощника достигнута; ждём синхронизации")
            elif self.next_shop_phase == "to_store":
                self.next_shop_phase = "at_store"
                self.next_shop_action_at = now
                self.write("[QUEST] дошли до метки магазина; ждём входной пикап из текущего пула")
            elif self.next_shop_phase == "to_pickup":
                self.next_shop_phase = "entry_ready"
                self.next_shop_action_at = now
                self.write("[QUEST] центр входного пикапа магазина достигнут")
            elif self.post_phase == "to_parking":
                self.post_phase = "find_pickup"
                self.post_due = now + 1.0
                self.write("[POST] метка парковки достигнута; ищем её текущий пикап")
            elif self.post_phase == "to_pickup":
                self.post_phase = "park_ready"
                self.post_due = max(now + 0.8, self.post_next_load_at)
                self.write("[POST] центр пикапа парковки достигнут")
            else:
                self.write("[QUEST] дошли до метки банка; ждём ответ сервера")
            return
        if not all(math.isfinite(value) and abs(value) < 10000 for value in position):
            self.quest_walk_target = None
            self.write("[QUEST] пеший маршрут остановлен: недопустимые координаты")
            return
        step = min(12.0 * dt, max(0.0, distance - 0.6)) if self.bank_phase == "to_helper" else (4.0 if self.bank_phase == "to_quest_helper" else 12.0) * dt
        ratio = min(1.0, step / distance)
        next_pos = tuple(position[i] + (target[i] - position[i]) * ratio for i in range(3))
        for axis, value in zip("xyz", next_pos):
            send_native(self.hwnd, f"!pos {axis} {value:.4f}")

    def stop(self):
        self.helper_reconnect_pending = False
        if self.client and self.client.poll() is None:
            hwnd = client_window(self.client.pid)
            if hwnd:
                user32 = ctypes.windll.user32
                user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostMessageW(hwnd, 0x0010, 0, 0)  # Asynchronous: a hung client cannot freeze both slots.
                try:
                    self.client.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        for proc in (self.client, self.relay):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
        self.client = self.relay = self.hwnd = None
        if self.session:
            self.session.cleanup()
            self.session = None
        self.log_offset = 0
        self.walk_target = None
        self.quest_walk_target = None
        self.bank_pickups = None
        self.bank_dynamic = False
        self.bank_entry_seen = False
        self.bank_exit_target = BANK_EXIT
        self.bank_phase = None
        self.bank_open_attempts = 0
        self.bank_pickup_attempts = 0
        self.bank_reward_pending = False
        self.bank_reward_retry = 0
        self.bank_helper_marker = None
        self.helper_resume_reward = False
        self.bank_done = False
        self.transfer_finished = False
        self.next_quest_index = 0
        self.next_quest_due = 0.0
        self.next_quest_requested = False
        self.post_phase = None
        self.post_due = 0.0
        self.post_gps_attempts = 0
        self.post_next_load_at = 0.0
        self.post_retry_count = 0
        self.post_sale_retries = 0
        self.post_pickup = None
        self.post_parking_marker = None
        self.story_chain_started = False
        self.cash_spawn_logged = False
        self.next_shop = self.next_shop_phase = None
        self.next_shop_marker = self.next_shop_entry = None
        self.next_shop_pickups.clear()
        self.pickup_pool.clear()
        self.next_shop_action_at = 0.0
        self.next_shop_attempts = 0
        self.next_shop_gps_attempts = 0
        self.bank_scan_started = False
        self.bank_quest_due = 0.0
        self.bank_quest_requested = False
        self.bank_goal_active = False
        self.bank_confirm_due = 0.0
        self.bank_attempts = 0
        for control in (self.bank_mode, self.next_mode, self.tutorial, self.register):
            control.setEnabled(True)
        self.use_proxy.setEnabled(True)
        self.proxy_box.setEnabled(True)
        self.nick.setEnabled(True)
        if self.session_nick:
            self.nick.setText(self.session_nick)
            self.session_nick = None
        self.walk_points = []
        self.route_coords = None
        self.route_display_finished = False
        self.fuel_exit_pending = False
        self.fuel_call_answered = False
        self.mine_arrived = False
        self.walk_start_at = 0.0
        self.arrival_due = 0.0
        self.pickup_sent_stage = 0
        self.parking_pickup_destroyed = False
        self.parking_pickup_id = None
        self.vehicle_entry_due = 0.0
        self.vehicle_entry_retry = 0
        self.tutorial_stage = 0
        self.shop_retry_due = 0.0
        self.shop_retry_count = 0
        self.shop_retry_phase = None
        self.tutorial_mode_set = False
        self.walk_paused = False
        self.network_stalled = False
        self.pause_button.setText("Пауза")
        self.waiting_for_start = False
        self.goal_status.setText("Обучение: ожидание")
        self.money_status.setText("Наличные: неизвестно")
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        self.status.setText("Не запущен")
        self.mode_status.setText("Режим: АФК")
        self.coords.setText("Координаты: ожидание подключения")

    def closeEvent(self, event):
        self.stop()
        super().closeEvent(event)



if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = BotWindow()
    window.show()
    sys.exit(app.exec())
