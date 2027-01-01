import asyncio
from collections import Counter
from io import BytesIO
from html import escape
import json
import logging
import math
import shutil
import threading
import time
import os
import re
import secrets
from ipaddress import IPv4Address, AddressValueError
from subprocess import TimeoutExpired
from urllib.parse import urlsplit

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import rakbot
from hacking import (HACKING_MAX_NICKS, HACKING_PASSWORDS, HACKING_WAVE_SIZE,
                     parse_hacking_nicks, run_hacking)
from promo import CODE as PROMO_CODE
from slava.routes import progress_text
from story_log import format_story_log
import stations
import brversion
from autopumping import cbt2_transfer
from chatmatch import is_allowed_autotext
from resources import MIB, memory_budget, launch_headroom
from proxies.proxy_check import configured_test
from proxies import free_proxies
import map_capture
from tempfile import TemporaryDirectory
from pathlib import Path


EXAMPLE_SERVER = ("80.66.82.51", 5125)

# Two clients must never join the server closer than this (seconds). Promo batches go in
# strictly one by one with this gap, and the next batch waits for it too.
BOT_LAUNCH_GAP_SEC = 15


def bot_launch_gap_sec():
    """Join gap between two clients — BOT_LAUNCH_GAP_SEC overrides the default 15 seconds."""
    try:
        value = int(os.environ.get("BOT_LAUNCH_GAP_SEC", BOT_LAUNCH_GAP_SEC))
    except (TypeError, ValueError):
        return BOT_LAUNCH_GAP_SEC
    return max(0, min(600, value))


def admin_ids(owner_id):
    values = load_settings().get(f"admins_{owner_id}", [])
    if not isinstance(values, list):
        return set()
    return {uid for uid in values if type(uid) is int and 0 < uid < 2**52 and uid != owner_id}


def allowed(update):
    owner_id = int(os.environ["BOT_OWNER_ID"])
    user = update.effective_user
    return user is not None and (user.id == owner_id or user.id in admin_ids(owner_id))


async def setadmin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    owner_id = int(os.environ["BOT_OWNER_ID"])
    if (not update.effective_chat or update.effective_chat.type != "private"
            or not update.effective_user or update.effective_user.id != owner_id):
        return
    reply = update.effective_message.reply_text
    args = context.args or []
    admins = admin_ids(owner_id)
    if not args:
        ids = ", ".join(map(str, sorted(admins))) or "нет"
        for offset in range(0, len(ids), 3500):
            await reply("Администраторы — " + ids[offset:offset + 3500]
                        + "\n/setadmin ID — выдать доступ\n/setadmin ID off — отозвать доступ")
        return
    if (len(args) > 2 or (len(args) == 2 and args[1].lower() != "off")
            or not re.fullmatch(r"[1-9][0-9]{0,15}", args[0]) or int(args[0]) >= 2**52):
        await reply("Укажите числовой Telegram ID. Пример — /setadmin 123456789 или /setadmin 123456789 off")
        return
    uid = int(args[0])
    if uid == owner_id:
        await reply("Права владельца задаются через BOT_OWNER_ID.")
        return
    revoke = len(args) == 2
    if revoke:
        admins.discard(uid)
    else:
        admins.add(uid)
    try:
        save_settings(**{f"admins_{owner_id}": sorted(admins)})
    except OSError:
        await reply("Не удалось сохранить права. Проверьте доступ к файлу настроек.")
        return
    await reply(f"Доступ для {uid} отозван." if revoke else
                f"Доступ для {uid} выдан. Администратор может открыть /start и управлять общими ботами.")


def max_bots(default=1):
    limit = int(os.environ.get("BOT_MAX", str(default)))
    if limit < 1:
        raise ValueError("BOT_MAX must be a positive integer")
    return limit


def bots(context):
    return context.bot_data.setdefault("bots", {})


def running(context):
    return any(
        task is not None and not task.done()
        for task in (context.bot_data.get("launch_task"), context.bot_data.get("promo_task"))
    ) or any(item["process"].poll() is None for item in bots(context).values())


_RSS_KIB_CACHE: dict[int, tuple[float, int]] = {}


def process_rss_kib(pid):
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return None
    now = time.monotonic()
    cached = _RSS_KIB_CACHE.get(pid_int)
    if cached is not None and now - cached[0] < 2.0:
        return cached[1]
    try:
        with open(f"/proc/{pid_int}/status", encoding="utf-8") as file:
            for line in file:
                if line.startswith("VmRSS:"):
                    val = int(line.split()[1])
                    _RSS_KIB_CACHE[pid_int] = (now, val)
                    if len(_RSS_KIB_CACHE) > 256:
                        _RSS_KIB_CACHE.clear()
                    return val
    except (OSError, ValueError, IndexError):
        pass
    return None


def bot_memory_kib(process):
    if process is None:
        return None
    mem_fn = getattr(process, "memory_kib", None)
    if callable(mem_fn):
        try:
            value = mem_fn()
            return int(value) if value and value > 0 else None
        except Exception:
            pass
    pid = getattr(process, "pid", None)
    return process_rss_kib(pid) if pid is not None else None


def _active_dodge_processes(data):
    runner = data.get("dodge_runner")
    if not isinstance(runner, dict):
        return []
    return [
        entry["process"]
        for entry in list((runner.get("active_entries") or {}).values())
        if entry.get("process") is not None and entry["process"].poll() is None
    ]


def resource_snapshot(data):
    budget = memory_budget()
    if budget is None:
        return None
    samples = [bot_memory_kib(entry["process"])
               for entry in data.get("bots", {}).values() if entry["process"].poll() is None]
    samples.extend(bot_memory_kib(proc) for proc in _active_dodge_processes(data))
    reserve, per_client, slots = launch_headroom(budget, [v for v in samples if v is not None])
    return (*budget, reserve, per_client, slots)


def resource_summary(data):
    snapshot = resource_snapshot(data)
    if snapshot is None:
        return "Лимит контейнера не обнаружен; защитный порог RAM недоступен."
    used, limit, reserve, per_client, slots = snapshot
    return (f"RAM контейнера: {used / MIB:.1f} / {limit / MIB:.1f} МиБ ({100 * used / limit:.1f}%)\n"
            f"Свободно: {max(0, limit - used) / MIB:.1f} МиБ\n"
            f"Резерв: {reserve / MIB:.1f} МиБ\n"
            f"Расчёт на нового бота: {per_client / MIB:.1f} МиБ\n"
            f"Дополнительных ботов по RAM: примерно {slots} (без учёта CPU и BOT_MAX)")


def memory_summary(data):
    active = [entry["process"] for entry in data.get("bots", {}).values()
              if entry["process"].poll() is None]
    active.extend(_active_dodge_processes(data))
    unique_pids = list(dict.fromkeys([os.getpid()] + [
        proc.pid for proc in active if getattr(proc, "pid", None) is not None
    ]))
    readings = [process_rss_kib(pid) for pid in unique_pids]
    available = [value for value in readings if value is not None]
    if not available:
        return ""
    summary = f"\nRAM приложения всего (RSS): {sum(available) / 1024:.1f} МиБ"
    if active:
        per_bot = [bot_memory_kib(proc) for proc in active]
        per_bot = [v for v in per_bot if v is not None]
        if per_bot:
            avg_mib = (sum(per_bot) / len(per_bot)) / 1024
            summary += f"\nВес 1 бота в памяти: ~{avg_mib:.1f} МиБ (активно: {len(active)})"
    return summary


def batch_summary(data):
    entries = data.get("bots", {})
    total = data.get("batch_total", len(entries))
    attempted = data.get("batch_attempted", len(entries))
    active = [entry for entry in entries.values() if entry["process"].poll() is None]
    snapshots = [read_state_info(entry) for entry in active]
    states = [item.get("state", "connecting") for item in snapshots]
    connected = sum(state in ("idle", "registering", "logging_in", "authenticated", "submitted") for state in states)
    in_world = sum(world_evidence(item) for item in snapshots)
    pending_raw = data.get("batch_pending_count")
    in_queue = pending_raw if type(pending_raw) is int else max(0, total - attempted)
    dead_count = sum(
        1
        for entry in entries.values()
        if entry["process"].poll() is not None and not entry.get("queued_retry")
    )
    return (
        f"Запущено процессов: {len(active)}/{total}\n"
        f"Соединение установлено: {connected}\n"
        f"🟢 В игре (получены игровые данные): {in_world}\n"
        f"Вход подтверждён протоколом: {states.count('authenticated')}\n"
        f"Регистрация отправлена, ждём игровые данные: {sum(item.get('state') == 'submitted' and not world_evidence(item) for item in snapshots)}\n"
        f"Ожидают соединения: {states.count('connecting')}\n"
        f"В очереди: {in_queue}\n"
        f"Не работают: {dead_count}"
    )


def selected_bot(context, args):
    entries = bots(context)
    if not args and len(entries) == 1:
        return next(iter(entries.values()))
    if len(args) == 1 and re.fullmatch(r"[0-9]{1,9}", args[0]):
        return entries.get(int(args[0]))
    return None


def keyboard(rows):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=action) for label, action in row]
        for row in rows
    ])


async def show_screen(update, text, **kwargs):
    """Edit a button's message; commands and text input start a new screen."""
    query = update.callback_query
    if query is not None and not getattr(query.message, "has_protected_content", False):
        try:
            return await query.edit_message_text(text, **kwargs)
        except BadRequest as exc:
            reason = str(exc).casefold()
            if "message is not modified" in reason:
                return
            if not any(item in reason for item in ("message to edit not found", "message can't be edited", "message cannot be edited")):
                raise
    return await update.effective_chat.send_message(text, **kwargs)


async def show_long_screen(update, title, body, markup):
    # Keep the current menu editable; preserve long diagnostics in separate pages.
    chunks = [body[i:i + 3000] for i in range(0, len(body), 3000)] or [""]
    await show_screen(update, title + "\n\n" + chunks[0], reply_markup=markup)
    for index, chunk in enumerate(chunks[1:], 2):
        await update.effective_message.reply_text(f"{title} ({index}/{len(chunks)})\n\n" + chunk)


_SETTINGS_CACHE = (None, None, {})


def load_settings():
    global _SETTINGS_CACHE
    path = rakbot.DATA / "settings.json"
    cached_path, cached_stamp, cached_data = _SETTINGS_CACHE
    try:
        st = path.stat()
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        if cached_path == path and cached_stamp == stamp:
            return dict(cached_data)
        data = json.loads(path.read_text())
        parsed = data if isinstance(data, dict) else {}
        _SETTINGS_CACHE = (path, stamp, parsed)
        return dict(parsed)
    except (OSError, ValueError):
        return {}


def save_settings(**changes):
    global _SETTINGS_CACHE
    data = load_settings()
    data.update(changes)
    rakbot.DATA.mkdir(mode=0o700, exist_ok=True)
    path = rakbot.DATA / "settings.json"
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o600)
        json.dump(data, file, ensure_ascii=False)
    tmp.replace(path)
    try:
        st = path.stat()
        _SETTINGS_CACHE = (path, (st.st_ino, st.st_mtime_ns, st.st_size), dict(data))
    except OSError:
        _SETTINGS_CACHE = (None, None, {})


def proxy_enabled():
    return load_settings().get("proxy") is True


def save_proxy(enabled):
    save_settings(proxy=enabled)


def auto_upgrade_enabled():
    return load_settings().get("auto_upgrade", True) is not False


def message_running(shared):
    task = shared.get("message_task")
    return task is not None and not task.done()


def stop_messages(shared):
    task = shared.pop("message_task", None)
    if task is not None and not task.done():
        task.cancel()
    number = shared.pop("message_bot", None)
    entries = shared.get("bots", {})
    targets = entries.values() if number == "auto" else [entries.get(number)]
    for entry in targets:
        if entry is None:
            continue
        proc = entry.get("process")
        clear_fn = getattr(proc, "clear_scheduled_chat", None)
        if callable(clear_fn):
            clear_fn()
            continue
        path = entry["status"].with_name("control_request.json")
        try:
            if json.loads(path.read_text()).get("action") == "scheduled_chat":
                path.unlink(missing_ok=True)
        except (OSError, ValueError, AttributeError):
            pass


def message_options():
    data = load_settings()
    texts = data.get("message_texts", [])
    interval = data.get("message_interval", 5)
    if not isinstance(texts, list) or not all(is_allowed_autotext(t) for t in texts):
        texts = []
    if type(interval) is not int or not 5 <= interval <= 86400:
        interval = 5
    return texts, interval


def auto_messages_enabled():
    return load_settings().get("message_auto") is True


def message_settings_keyboard():
    auto_label = "🟢 Автозапуск: ВКЛ" if auto_messages_enabled() else "⚪ Автозапуск: ВЫКЛ"
    return keyboard([
        [(auto_label, "settings:text_auto")],
        [("📝 Список текстов", "settings:text_list")],
        [("⏱ Интервал", "settings:text_interval")],
        [("⏹ Остановить автотекст", "settings:text_stop")],
        [("↩ Назад", "settings")],
    ])


async def show_message_settings(update, context, action):
    context.user_data.clear()
    if action in ("settings:text_stop", "settings:text_auto"):
        enabled = action == "settings:text_auto" and not auto_messages_enabled()
        try:
            save_settings(message_auto=enabled)
        except OSError:
            await show_screen(update, "Не удалось сохранить настройки.", reply_markup=message_settings_keyboard())
            return
        if not enabled and (action == "settings:text_stop" or context.bot_data.get("message_bot") == "auto"):
            stop_messages(context.bot_data)
    texts, interval = message_options()
    if action == "settings:text_list":
        context.user_data["step"] = "message_texts"
        body = (
            "Пришлите тексты одним сообщением, каждый с новой строки (до 20, до 240 байт каждый). "
            "«Очистить» удалит список. Поддерживаются обычный чат и чат-команды (например, /v текст, /s текст, /n текст)."
        )
    elif action == "settings:text_interval":
        context.user_data["step"] = "message_interval"
        body = "Введите интервал в секундах от 5 до 86400."
    else:
        active = context.bot_data.get("message_bot") if message_running(context.bot_data) else None
        active_text = "автоочередь" if active == "auto" else active if active is not None else "нет"
        auto = "ВКЛ" if auto_messages_enabled() else "ВЫКЛ"
        body = f"📝 Тексты для автосообщений\nИнтервал: {interval} сек.\nАвтозапуск: {auto}\nАктивный бот: {active_text}\n\n"
        body += ("\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))[:2500] if texts else "Список пуст.")
        body += ("\n\nАвтотекст работает на каждом боте на каждом сервере, пока включён "
                 "(боты пишут по очереди с задержкой 1 сек. друг после друга, не одновременно)."
                 "\nОдин общий интервал для всех аккаунтов. Ручной запуск: Статус → нужный бот → Автотекст.")
    await show_screen(update, body, reply_markup=message_settings_keyboard())


async def receive_message_settings(update, context, value):
    step = context.user_data.get("step")
    if step == "message_texts":
        texts = [] if value.casefold() == "очистить" else list(dict.fromkeys(t.strip() for t in value.splitlines() if t.strip()))
        if len(texts) > 20 or any(not is_allowed_autotext(t) for t in texts):
            await show_screen(
                update,
                "До 20 текстов (каждый до 240 байт). Разрешены обычные фразы и чат-команды вроде «/v текст», «/s текст», «/n текст». Повторите.",
            )
            return
        changes = {"message_texts": texts}
    else:
        if not re.fullmatch(r"[0-9]{1,5}", value) or not 5 <= int(value) <= 86400:
            await show_screen(update, "Введите от 5 до 86400 секунд.")
            return
        changes = {"message_interval": int(value)}
    try:
        save_settings(**changes)
    except OSError:
        await show_screen(update, "Не удалось сохранить настройки.")
        return
    stop_messages(context.bot_data)
    await show_message_settings(update, context, "settings:texts")


def is_cbt2_entry(entry):
    ep = str(entry.get("endpoint") or "")
    if ":" not in ep:
        return False
    host, raw_port = ep.rsplit(":", 1)
    try:
        return brversion.is_version_endpoint(host.strip(), int(raw_port))
    except (TypeError, ValueError):
        return False


def cbt2_autotext_ready(entry, state_info=None):
    if state_info is None:
        state_info = read_state_info(entry)
    if "cbt2_autotext_ready" in state_info:
        return bool(state_info["cbt2_autotext_ready"])
    if not is_cbt2_entry(entry):
        return True
    details = read_status(entry)
    if "cbt2_autotext_ready" in details:
        return bool(details["cbt2_autotext_ready"])
    cbt = details.get("cbt2_setup")
    if isinstance(cbt, dict) and cbt.get("enabled"):
        return cbt.get("state") in ("done", "partial")
    return False


def autotext_ready(entry):
    if entry["process"].poll() is not None:
        return False
    state = read_state_info(entry)
    return state.get("state") == "authenticated" or world_evidence(state)


def all_accounts_ready_for_broadcast(shared):
    """True only when no batch accounts are still connecting and all live accounts entered the game."""
    entries = shared.get("bots") or {}
    if not entries:
        return False
    launch = shared.get("launch_task")
    launch_active = launch is not None and not launch.done()
    if launch_active and not shared.get("batch_queue_settled", False):
        return False
    if int(shared.get("batch_pending_count") or 0) > 0:
        return False
    if int(shared.get("batch_connecting_count") or 0) > 0:
        return False
    total = int(shared.get("batch_total") or 0)
    attempted = int(shared.get("batch_attempted") or 0)
    if launch_active and total > 0 and attempted < total and not shared.get("stop_launch"):
        return False
    live_entries = []
    for entry in entries.values():
        if entry.get("launch_pending") or entry.get("spawn_relogging"):
            return False
        if entry["process"].poll() is None:
            live_entries.append(entry)
        elif launch_active and not entry.get("stop_requested") and not entry.get("requeued"):
            if entry.get("entered") or read_state(entry) == "server_loading":
                return False
    if not live_entries:
        return False
    for entry in live_entries:
        st_info = read_state_info(entry)
        if not world_evidence(st_info):
            return False
        if not cbt2_autotext_ready(entry, st_info):
            return False
    return True


def queue_scheduled_message(entry, texts):
    job = {"action": "scheduled_chat", "value": secrets.choice(texts), "time": time.time()}
    proc = entry.get("process")
    enq = getattr(proc, "enqueue_control", None)
    if callable(enq):
        return bool(enq(job))
    path = entry["status"].with_name("control_request.json")
    if path.exists():
        return False
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False))
    tmp.replace(path)
    return True


async def periodic_messages(shared, entry, texts, interval):
    try:
        next_send_at = time.monotonic() + interval
        while entry["process"].poll() is None:
            if not autotext_ready(entry):
                return
            entries = shared.get("bots") or {}
            batch_waiting = (
                (len(entries) > 1 or (shared.get("launch_task") is not None and not shared["launch_task"].done()))
                and not all_accounts_ready_for_broadcast(shared)
            )
            if batch_waiting or not cbt2_autotext_ready(entry):
                await asyncio.sleep(min(1.0, max(0.05, interval)))
                continue
            remaining = next_send_at - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(min(1.0, remaining))
                continue
            queue_scheduled_message(entry, texts)
            next_send_at = time.monotonic() + interval
    except OSError:
        logging.getLogger(__name__).warning("Autotext stopped: request write failed")


BOT_CHAT_STAGGER_SEC = 1.0


async def periodic_auto_messages(shared, texts, interval):
    try:
        next_send_at = time.monotonic() + interval
        while True:
            entries = shared.get("bots", {})
            launch = shared.get("launch_task")
            if (launch is None or launch.done()) and not any(
                    entry["process"].poll() is None for entry in entries.values()):
                return
            if not all_accounts_ready_for_broadcast(shared):
                await asyncio.sleep(min(1.0, max(0.05, interval)))
                continue
            remaining = next_send_at - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(min(1.0, remaining))
                continue
            round_started_at = time.monotonic()
            last_sent_at = 0.0
            for idx, entry in enumerate(list(entries.values()), 1):
                if (launch is None or launch.done()) and not any(
                        item["process"].poll() is None for item in shared.get("bots", {}).values()):
                    return
                if not all_accounts_ready_for_broadcast(shared):
                    break
                if entry["process"].poll() is not None:
                    continue
                if last_sent_at > 0.0 and BOT_CHAT_STAGGER_SEC > 0:
                    stagger_deadline = last_sent_at + BOT_CHAT_STAGGER_SEC
                    while True:
                        wait_rem = stagger_deadline - time.monotonic()
                        if wait_rem <= 0:
                            break
                        if (launch is None or launch.done()) and not any(
                                item["process"].poll() is None for item in shared.get("bots", {}).values()):
                            return
                        await asyncio.sleep(min(0.2, wait_rem))
                    if entry["process"].poll() is not None or not all_accounts_ready_for_broadcast(shared):
                        continue
                st_info = read_state_info(entry)
                if world_evidence(st_info) and cbt2_autotext_ready(entry, st_info):
                    if queue_scheduled_message(entry, texts):
                        last_sent_at = time.monotonic()
                if idx % 25 == 0:
                    await asyncio.sleep(0)
            base_next = round_started_at + interval
            if last_sent_at > 0.0 and BOT_CHAT_STAGGER_SEC > 0:
                next_send_at = max(base_next, last_sent_at + BOT_CHAT_STAGGER_SEC)
            else:
                next_send_at = time.monotonic() + interval
    except OSError:
        logging.getLogger(__name__).warning("Autotext stopped: request write failed")


async def toggle_messages(update, context, number):
    entry = selected_bot(context, [number])
    shared = context.bot_data
    if entry is None:
        await show_screen(update, "Бот не найден.", reply_markup=menu())
        return
    if message_running(shared):
        if shared.get("message_bot") == int(number):
            stop_messages(shared)
            message = "Автотекст остановлен."
        elif shared.get("message_bot") == "auto":
            message = "Работает автоочередь. Отключите её в настройках текстов для ручного запуска."
        else:
            message = "Автотекст уже работает на другом боте. Сначала остановите его."
    else:
        texts, interval = message_options()
        if not texts:
            message = "Сначала заполните список текстов в настройках."
        elif not autotext_ready(entry):
            message = "Нужен работающий бот с подтверждённым входом."
        else:
            shared["message_bot"] = int(number)
            shared["message_task"] = asyncio.create_task(periodic_messages(shared, entry, texts, interval))
            if cbt2_autotext_ready(entry):
                message = f"Автотекст включён. Первое сообщение через {interval} сек. Остановить можно здесь или в настройках."
            else:
                message = "Автотекст включён и запустится автоматически сразу после завершения автопрокачки CBT2."
    await show_screen(update, message, reply_markup=bot_keyboard(context, int(number), entry))


def manage_keyboard():
    return keyboard([
        [("🚶 Идти за персонажем", "manage:follow")],
        [("🔁 Повтор текста", "manage:repeat")],
        [("🚉 Спавн", "manage:spawn")],
        [("↩ Назад", "status")],
    ])


def spawn_keyboard():
    rows = [[(name, f"manage:spawn:{index}")]
            for index, name in enumerate(stations.STATION_NAMES)]
    rows.append([("↩ Назад", "manage")])
    return keyboard(rows)


async def show_manage(update, context, note=""):
    shared = context.bot_data
    follow = shared.get("follow_target")
    repeat = shared.get("repeat_target")
    spawn = shared.get("spawn_target")
    body = ("🎛 Управление ботами\n\n"
            f"🚶 Боты идут за: {follow if follow else 'не выбрано'}\n"
            f"🔁 Боты повторяют текст: {repeat if repeat else 'не выбрано'}\n"
            f"🚉 Спавн: {spawn if spawn else 'не выбрано'}\n\n"
            "«Идти за персонажем»: укажи ник — каждый бот пойдёт за ним в реальном времени, "
            "как только тот появится в зоне видимости.\n"
            "«Повтор текста»: укажи ник своего персонажа — все боты по очереди (с интервалом 1 сек.) "
            "повторят каждое его сообщение в чате.\n"
            "«Спавн»: выбери вокзал из списка — каждый бот будет перезаходить в игру, пока "
            "не окажется в 500 м от выбранного вокзала (ближайшие вокзалы вместо координат "
            "видны в статусе бота).\n"
            "Чтобы отключить функцию, пришли «Стоп» в её пункте.\n")
    if note:
        body += "\n" + note
    await show_screen(update, body, reply_markup=manage_keyboard())


async def receive_manage(update, context, value):
    data = context.user_data
    step = data.get("step")
    shared = context.bot_data
    text = value.strip()
    if text.casefold() in ("стоп", "stop", "выкл", "off"):
        target = None
        note = "Функция выключена."
    elif step == "manage_spawn":
        target = stations.match_station(text)
        if target is None:
            await show_screen(update,
                              "Не нашёл такой вокзал. Выбери кнопкой из списка или пришли "
                              "точное название, либо «Стоп», чтобы выключить.",
                              reply_markup=spawn_keyboard())
            return
        note = (f"Готово: каждый бот перезаходит в игру, пока не окажется на вокзале "
                f"{target} (500 м).")
    elif re.fullmatch(r"[A-Za-z0-9_\[\]]{1,32}", text):
        target = text.casefold()
        note = f"Готово: {'боты идут за ' if step == 'manage_follow' else 'боты повторяют текст '} {text}."
    else:
        await show_screen(update, "Некорректный ник: буквы, цифры, _ и [] до 32 символов, либо «Стоп».",
                          reply_markup=manage_keyboard())
        return
    data.clear()
    shared[{"manage_follow": "follow_target", "manage_repeat": "repeat_target",
            "manage_spawn": "spawn_target"}[step]] = target
    broadcast_manage(shared)
    start_manage_sync(shared)
    start_spawn_sync(shared)
    await show_manage(update, context, note)


def queue_bot_control(entry, action, value):
    job = {"action": action, "value": value, "time": time.time()}
    proc = entry.get("process")
    enq = getattr(proc, "enqueue_control", None)
    if callable(enq):
        return bool(enq(job))
    path = entry["status"].with_name("control_request.json")
    if path.exists():
        return False
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False))
    tmp.replace(path)
    return True


PROMO_PASSWORD = "444444"


def promo_round_pause_sec():
    """Pause between two «Безлимит» batches — `PROMO_ROUND_PAUSE_SEC`, otherwise the join gap."""
    try:
        return float(os.environ.get("PROMO_ROUND_PAUSE_SEC", BOT_LAUNCH_GAP_SEC))
    except (TypeError, ValueError):
        return float(BOT_LAUNCH_GAP_SEC)


UNLIMITED_ROUND_PAUSE = promo_round_pause_sec()
# batches without a single reward in a row — the server is busy or the queue was
# cut by the RAM guard, so «Безлимит» stops instead of burning the server forever
UNLIMITED_FAILED_ROUNDS = 3


PROMO_BATCH_SIZE = 5


def promo_batch_limit():
    """How many accounts one promo batch («Промо-М67» / «♾ Безлимит») takes at a time.

    The batch size is the owner's `BOT_MAX`, exactly as in the first «♾ Безлимит»:
    a host with `BOT_MAX=999` runs a batch of 999 accounts, one join every
    `bot_launch_gap_sec()` seconds, and the next batch starts only after this one
    collected its rewards. Without `BOT_MAX` the batch is `PROMO_BATCH_SIZE`.
    """
    return max_bots(default=PROMO_BATCH_SIZE)


ONLINE_NICKS_TTL = 30.0
_ONLINE_NICKS = {}
# «Ник занят» costs a whole rejoin, so a promo batch is allowed to try more nicknames.
PROMO_NICK_RETRY_LIMIT = 10


def online_nicks(ip, port, *, refresh=False):
    """Who is on the server right now — cached briefly so one batch does not re-query per nick."""
    key = (str(ip), int(port))
    now = time.monotonic()
    cached = _ONLINE_NICKS.get(key)
    if not refresh and cached is not None and now - cached[0] < ONLINE_NICKS_TTL:
        return cached[1]
    busy = rakbot.server_online_nicks(*key)
    _ONLINE_NICKS[key] = (now, busy)
    return busy


def promo_batch_nicks(ip, port, count, busy=None):
    """Fresh random RP `Name_Surname` nicknames for the next promo batch.

    Every name is a real RP pair (Ivan_Petrov), never a nickname that is already online on
    this server, already saved in `.bbot/profiles/` or handed out earlier in the batch — so
    each unlimited round enters with brand-new accounts under other nicknames.
    """
    if busy is None:
        busy = online_nicks(ip, port)
    used, nicks = set(), []
    for _ in range(count):
        nick = rakbot.random_rp_nick(ip, port, used, busy=busy)
        used.add(nick.casefold())
        nicks.append(nick)
    return nicks


async def collect_promo_account(nick, run_id, shared, launch_task):
    result = {"nick": nick, "rewards": [], "collected": False}
    entry = None
    deadline = None
    queued_at = None
    while deadline is None or time.monotonic() < deadline:
        if entry is not None:
            snapshot = read_status(entry).get("promo")
            if isinstance(snapshot, dict) and snapshot.get("run_id") == run_id:
                result.update({key: value for key, value in snapshot.items() if key != "run_id"})
                if result["status"] == "ok" and result.get("collected") and entry.get("promo_batch"):
                    # Mark this as intentional before either launch loop sees the disconnect.
                    entry["stop_requested"] = True
                    entry["promo_completed"] = dict(snapshot)
                    try:
                        await stop_process(entry)
                    except (OSError, TimeoutExpired):
                        logging.getLogger(__name__).exception("Failed to stop completed promo client")
                if result["status"] in ("ok", "error"):
                    return result

            if shared["stop_launch"] or entry["process"].poll() is not None:
                result.setdefault("step", "spawn")
                result.setdefault("stage", "Первый спавн")
                return {**result, "status": "error", "error": "Игровой клиент остановился"}
            if queued_at is not None and "status" not in result and time.monotonic() - queued_at >= 20:
                error = "Игровой клиент не подтвердил запуск промо-сценария"
                entry["promo_error"] = error
                return {**result, "status": "error", "step": "queue",
                        "stage": "Очередь клиента", "error": error}
        else:
            # Account slots can be replaced by connection retries. Pin the worker
            # only once it has accepted the promo job, so actions aren't replayed.
            candidate = next(
                (item for item in reversed(list(shared["bots"].values())) if item.get("promo_original_nick", item["nick"]) == nick),
                None,
            )
            if shared["stop_launch"]:
                return {**result, "status": "error", "step": "launch",
                        "stage": "Запуск", "error": "Запуск остановлен"}
            if candidate is not None:
                result["nick"] = candidate["nick"]
            if candidate is not None and candidate["process"].poll() is None:
                if read_state(candidate) in ("authenticated", "submitted"):
                    try:
                        queued = queue_bot_control(candidate, "promo", run_id)
                    except OSError:
                        return {**result, "status": "error", "step": "queue",
                                "stage": "Очередь клиента", "error": "Не удалось записать запрос"}
                    if queued:
                        candidate["promo_queued"] = True
                        entry = candidate
                        queued_at = time.monotonic()
                        deadline = queued_at + 250
                if deadline is None and (shared["batch_queue_settled"] or launch_task.done()):
                    deadline = time.monotonic() + 60
            elif shared["batch_queue_settled"] or launch_task.done():
                return {**result, "status": "error", "step": "launch",
                        "stage": "Запуск", "error": "Аккаунт не запустился"}
        await asyncio.sleep(0.75)

    if entry is not None:
        result.setdefault("step", "queue")
        result.setdefault("stage", "Очередь клиента")
        error = "Клиент не завершил обработку промокода вовремя"
    else:
        result.update(step="spawn", stage="Первый спавн")
        error = "Клиент не вошёл в игру или был занят"
    return {**result, "status": "error", "error": error}


def format_virts(total):
    return f"{total:,}".replace(",", ".")


def promo_virts(drops):
    return drops[2] * 1_000_000 + drops[1] * 300_000


PROMO_WEAPONS = ((11, "Старина"), (12, "М-67"), (13, "Лямбда-3"))


def promo_caption(accounts, note=None, totals=None):
    completed = sum(a["status"] == "ok" for a in accounts)
    lines = [] if note is None else [str(note)]
    lines.append(f"Промокод {PROMO_CODE}. Награда получена на {completed} из {len(accounts)} аккаунтов.")
    drops = Counter()
    winners = []
    unknown = 0
    for account in accounts:
        rewards = account.get("rewards") or []
        # Count each rolled award once, regardless of its denomination or item count.
        drops.update(r.get("award_id") for r in rewards)
        if any(r.get("award_id") == 12 for r in rewards):
            winners.append(account["nick"])
        if not rewards or any(not r.get("name") for r in rewards):
            unknown += 1
    total = promo_virts(drops)
    amount = format_virts(total)
    weapons = [
        f"{name} × {drops[award_id]}"
        for award_id, name in PROMO_WEAPONS
        if drops[award_id]
    ]
    if unknown == len(accounts):
        lines.extend(["💰 Сумма виртов неизвестна", "🔫 Нет данных об оружии"])
    else:
        scope = "по известным наградам" if unknown else "всего"
        lines.append(f"💰 Виртов {scope} — {amount} ₽")
        if weapons:
            lines.append("🔫 Выпало оружие — " + ", ".join(weapons))
        else:
            lines.append("🔫 Среди известных наград оружия нет" if unknown else "🔫 Оружие не выпало")
    if winners:
        lines.extend(["", "✅ М-67 выпало у игроков", *winners[:10]])
        if len(winners) > 10:
            lines.append(f"Ещё {len(winners) - 10} — в rewards.json")
    if unknown:
        lines.append(f"⚠️ Неполные данные о призах у {unknown} из {len(accounts)} аккаунтов.")
    if totals:
        lines.extend(["", f"♾ За запуск · партий: {totals['rounds']}"
                      f" · новых аккаунтов: {totals['accounts']}"
                      f" · с наградой: {totals['completed']}"])
    return "\n".join(lines)


def report_channel_key():
    return "reward_channel_" + os.environ["BOT_OWNER_ID"]


async def setchannel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if (not update.effective_chat or update.effective_chat.type != "private"
            or not update.effective_user or update.effective_user.id != int(os.environ["BOT_OWNER_ID"])):
        return
    message = update.effective_message
    args = context.args or []
    key = report_channel_key()
    if args == ["off"]:
        save_settings(**{key: None})
        await message.reply_text("Отправка отчётов в канал отключена.")
        return
    origin = getattr(message.reply_to_message, "forward_origin", None)
    if not args and getattr(origin, "type", None) == "channel":
        target = origin.chat.id
    elif len(args) == 1 and re.fullmatch(r"-100[0-9]{1,13}", args[0]):
        target = int(args[0])
    else:
        await message.reply_text(
            f"Канал отчётов — {load_settings().get(key) or 'не задан'}.\n"
            "Ответьте командой /setchannel на пересланный пост или укажите /setchannel -100…\n"
            "Участники увидят пароли в rewards.json. Отключение — /setchannel off")
        return
    try:
        channel = await context.bot.get_chat(target)
        if channel.type != "channel" or channel.username:
            await message.reply_text("Для отчёта с паролями выберите закрытый канал.")
            return
        member = await context.bot.get_chat_member(target, context.bot.id)
        if not getattr(member, "can_post_messages", False):
            await message.reply_text("Дайте боту право публиковать сообщения в канале.")
            return
    except TelegramError:
        await message.reply_text("Не удалось проверить канал. Проверьте ID и права бота.")
        return
    save_settings(**{key: target})
    await message.reply_text(f"Отчёты с паролями будут отправляться в «{channel.title}» ({target}). "
                             "Отключение — /setchannel off")


def promo_report_payload(shared, accounts, ip, port):
    """rewards.json rows for one promo batch: nick, server, password and reward names."""
    server = f"{ip}:{port}"
    passwords = {
        entry["nick"]: entry.get("password")
        for entry in shared["bots"].values()
        if entry.get("promo_batch") and entry.get("endpoint") == server
    }
    return [
        {
            "nick": account["nick"],
            "server": server,
            "password": passwords.get(account["nick"]),
            "rewards": [
                reward.get("name") or f"ID {reward['award_id']}"
                for reward in account["rewards"]
            ],
        }
        for account in accounts
    ]


async def collect_promo_batch(shared, launch_task, nicks, ip, port):
    """Wait for the promo reward of every account of the batch and build rewards.json."""
    run_id = secrets.token_hex(8)
    accounts = await asyncio.gather(
        *(collect_promo_account(nick, run_id, shared, launch_task) for nick in nicks)
    )
    return accounts, promo_report_payload(shared, accounts, ip, port)


async def deliver_promo_report(chat, accounts, report, *, note=None, totals=None):
    text = json.dumps(report, ensure_ascii=False, indent=2)
    caption = promo_caption(accounts, note=note, totals=totals)
    if len(caption) > 1000:  # Telegram caps a document caption at 1024 characters
        caption = "\n".join(caption[:1000].splitlines()[:-1])
    payload = text.encode("utf-8")
    with BytesIO(payload) as document:
        await chat.send_document(document=document, filename="rewards.json", caption=caption)
    key = report_channel_key()
    target = load_settings().get(key)
    if type(target) is not int or target >= 0:
        return
    try:
        bot = chat.get_bot()
        channel = await bot.get_chat(target)
        if channel.type != "channel" or channel.username:
            await chat.send_message("Отчёт не опубликован. Канал больше не является закрытым.")
            return
        if load_settings().get(key) != target:
            return
        with BytesIO(payload) as document:
            await bot.send_document(chat_id=target, document=document, filename="rewards.json",
                                    caption=caption, protect_content=True)
    except TelegramError:
        await chat.send_message("Не удалось отправить rewards.json в канал. Проверьте права бота.")


async def send_promo_report(chat, shared, launch_task, nicks, ip, port):
    if chat.type != "private":
        return
    accounts, report = await collect_promo_batch(shared, launch_task, nicks, ip, port)
    await deliver_promo_report(chat, accounts, report)


async def wait_batch_off(shared, timeout=10.0):
    """Block until no client of the running batch is still connected, so joins never overlap."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while any(item["process"].poll() is None for item in shared.get("bots", {}).values()):
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.2)
    return True


async def start_promo_batch(shared, chat, nicks, ip, port, progress):
    """Register one fresh promo batch — five new accounts — and start its launch queue."""
    entries = shared.setdefault("bots", {})
    await wait_batch_off(shared)
    stop_messages(shared)
    entries.clear()
    shared["batch"] = secrets.token_hex(4)
    accounts = [(nick, PROMO_PASSWORD) for nick in nicks]
    shared.update(
        batch_total=len(accounts),
        batch_attempted=0,
        batch_pending_count=len(accounts),
        batch_connecting_count=0,
        batch_queue_settled=False,
        auto_proxy_refreshes=0,
    )
    if progress is None:
        progress = await chat.send_message(
            "📡 Статус подключений\n\nПодготовка запуска\n\n" + batch_summary(shared)
        )
    shared["launch_task"] = asyncio.create_task(
        run_batch(shared, accounts, ip, port, "auto", progress, False, promo_batch=True, unlimited=True)
    )
    return progress


async def stop_promo_batch(shared):
    """Stop clients of a finished batch that outlived their promo run, before the next batch."""
    leftovers = [item for item in shared.get("bots", {}).values() if item["process"].poll() is None]
    if leftovers:
        await stop_all_processes(leftovers)


async def promo_round_pause(shared, publish, totals, pause_sec):
    """Short pause between unlimited rounds. Returns False once the run has been stopped."""
    if pause_sec <= 0:
        return not shared.get("stop_launch")
    deadline = asyncio.get_running_loop().time() + pause_sec
    while True:
        if shared.get("stop_launch"):
            return False
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return True
        await publish(f"♾ Партия #{totals['rounds']} закончена. Новые аккаунты через {math.ceil(remaining)} сек.")
        await asyncio.sleep(min(1.0, remaining))


async def run_promo_unlimited(chat, shared, ip, port, nicks, progress, *, pause_sec=UNLIMITED_ROUND_PAUSE,
                              failed_rounds_limit=UNLIMITED_FAILED_ROUNDS):
    """«♾ Безлимит» — same scenario as «Промо-М67», but the loop never ends on its own.

    A batch of `promo_batch_limit()` (the host's `BOT_MAX`) new accounts gets the promo
    code and the rewards are collected; the next batch of accounts with other random
    nicknames starts once this one is off the server.
    Every report carries all accounts that collected a reward since the run started (not
    only the last five) with the money and the weapons gathered so far. Nothing has to be
    typed: the loop keeps going until «⏹ Остановить всех» (or /stop) is pressed.
    """
    if chat.type != "private":
        return
    limit = promo_batch_limit()
    totals = {"rounds": 0, "accounts": 0, "completed": 0}
    seen, rows, counted = [], [], set()
    empty_streak = 0
    reason = ""
    shown = {"text": None}

    async def publish(header):
        text = "📡 Статус подключений\n\n" + header + "\n\n" + batch_summary(shared)
        if text == shown["text"]:
            return
        shown["text"] = text
        try:
            await progress.edit_text(text)
        except TelegramError:
            pass

    try:
        while nicks:
            totals["rounds"] += 1
            await publish(f"♾ Безлимит · партия #{totals['rounds']}\n" + ", ".join(nicks))
            await start_promo_batch(shared, chat, nicks, ip, port, progress)
            accounts, report = await collect_promo_batch(shared, shared["launch_task"], nicks, ip, port)
            totals["accounts"] += len(accounts)
            seen.extend(accounts)
            # Награда после каждой партии, но в JSON — все аккаунты с наградами за весь запуск.
            fresh = 0
            for account, row in zip(accounts, report):
                nick = str(row.get("nick") or account.get("nick") or "").casefold()
                if account.get("status") != "ok" or not account.get("rewards") or nick in counted:
                    continue
                counted.add(nick)
                rows.append(row)
                fresh += 1
            totals["completed"] += fresh
            await stop_promo_batch(shared)
            if rows and (fresh or not shared.get("stop_launch")):
                try:
                    await deliver_promo_report(
                        chat, list(seen), list(rows),
                        note=(f"♾ Безлимит · партия #{totals['rounds']} · {ip}:{port}"
                              f" · новых с наградой: {fresh}"),
                        totals=totals,
                    )
                except TelegramError:
                    logging.getLogger(__name__).exception("Failed to deliver the unlimited rewards report")
            empty_streak = 0 if fresh else empty_streak + 1
            if shared.get("stop_launch"):
                break
            if empty_streak >= failed_rounds_limit:
                reason = f" — {empty_streak} партий подряд без наград"
                await publish(f"♾ Безлимит остановлен:{reason}. Проверь сервер, прокси и свободную RAM.")
                break
            if not await promo_round_pause(shared, publish, totals,
                                           pause_sec if fresh else pause_sec * 4):
                break
            try:
                nicks = await asyncio.to_thread(promo_batch_nicks, ip, port, limit)
            except ValueError as exc:
                reason = f" — {exc}"
                break
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.getLogger(__name__).error("Unlimited promo loop failed: %s", type(exc).__name__)
        reason = f" — сбой очереди ({type(exc).__name__})"
    finally:
        shared["batch_pending_count"] = 0
        shared["batch_connecting_count"] = 0
        shared["batch_queue_settled"] = True
        shared["promo_loop"] = None
        stopped = shared.get("stop_launch")
        text = (("🛑 Безлимит остановлен" if stopped else "♾ Безлимит завершён") + reason + (
            f"\n\nПартий: {totals['rounds']} · новых аккаунтов: {totals['accounts']}"
            f" · с наградой: {totals['completed']}"
        ))
        if len(text) > 3600:
            text = text[:3600]
        try:
            await progress.edit_text(text + "\n\n" + batch_summary(shared))
        except TelegramError:
            pass


def broadcast_manage(shared):
    targets = {"follow": shared.get("follow_target"), "repeat": shared.get("repeat_target")}
    pending = 0
    for entry in shared.get("bots", {}).values():
        if entry["process"].poll() is not None:
            continue
        st_info = read_state_info(entry)
        details = None
        for action, value in targets.items():
            key = f"{action}_target"
            if key in st_info:
                cur = st_info.get(key)
            else:
                if details is None:
                    details = read_status(entry)
                cur = details.get(key)
            norm_cur = cur.casefold() if isinstance(cur, str) and cur else None
            norm_val = value.casefold() if isinstance(value, str) and value else None
            if norm_cur == norm_val:
                continue
            if queue_bot_control(entry, action, value):
                pending += 1
    return pending


async def manage_sync(shared):
    try:
        while True:
            broadcast_manage(shared)
            if not shared.get("follow_target") and not shared.get("repeat_target"):
                break
            await asyncio.sleep(5)
    except OSError:
        logging.getLogger(__name__).warning("Manage sync stopped: request write failed")
    finally:
        shared.pop("manage_task", None)


def start_manage_sync(shared):
    task = shared.get("manage_task")
    if task is None or task.done():
        shared["manage_task"] = asyncio.create_task(manage_sync(shared))


async def spawn_relog(shared, number, entry, target):
    """Перезайти тем же аккаунтом: цель — спавн в 500 м от вокзала target."""
    ip, _, port = str(entry.get("endpoint") or "").partition(":")
    if not ip or not port:
        return
    mode = entry.get("mode") or "existing"
    # Повторный заход уже зарегистрированного аккаунта — это логин, а не новая
    # регистрация. Иначе сервер отвечает «Ник уже занят» (r=1) и процесс падает.
    if mode == "auto" and entry.get("account_ready"):
        mode = "existing"
    attempts = int(entry.get("spawn_attempts") or 0) + 1
    entry["spawn_attempts"] = attempts
    entry["spawn_note"] = f"Ищет спавн {target} — перезаход №{attempts}"
    entry["spawn_next_try"] = time.monotonic() + 25
    entry.pop("spawn_wait_since", None)
    entry.pop("nick_busy_since", None)
    entry.pop("state_cache", None)
    entry["spawn_relogging"] = True
    try:
        process = entry.get("process")
        if process is not None and process.poll() is None:
            await stop_process(entry)
        if (shared.get("spawn_target") != target or shared.get("stop_launch")
                or entry.get("stop_requested")):
            return
        relog_proxy = None if brversion.is_direct_only_endpoint(ip, int(port)) else entry.get("proxy_slot")
        process, status = await asyncio.to_thread(
            rakbot.launch, ip, int(port), entry["nick"], mode,
            entry.get("password"), relog_proxy, bool(entry.get("tutorial_enabled")))
        entry.update(process=process, status=status, entered=False, proxy=bool(relog_proxy))
        if shared.get("stop_launch") or entry.get("stop_requested"):
            await stop_process(entry)
    except Exception as exc:
        entry["spawn_note"] = f"Перезаход №{attempts} не удался: {type(exc).__name__}"
    finally:
        entry.pop("spawn_relogging", None)


STUCK_RELOG_SECONDS = 90  # дольше не заходит в игру — перекатываем спавн заново
NICK_BUSY_WAIT = 75       # «Ник занят»/«нужна регистрация» — ждём перед повтором


async def spawn_tick(shared):
    target = shared.get("spawn_target")
    if not target:
        return
    now = time.monotonic()
    for number, entry in list((shared.get("bots") or {}).items()):
        if shared.get("spawn_target") != target or shared.get("stop_launch"):
            return
        if (entry.get("mode") not in ("existing", "auto") or entry.get("requeued")
                or entry.get("launch_pending") or entry.get("stop_requested")
                or entry.get("spawn_relogging")):
            continue
        if entry.get("spawn_ok_target") == target:
            continue
        if now < float(entry.get("spawn_next_try") or 0):
            continue
        try:
            process = entry.get("process")
            alive = process is not None and process.poll() is None
            details = read_status(entry)
            state = read_state(entry)
            # Сервер шлёт координаты редко (OnSetPosition); живая позиция — в character.
            character = details.get("character") or {}
            coords = details.get("position") or character.get("position")
            if not isinstance(coords, (list, tuple)) or len(coords) != 3:
                coords = None
            entered = state in ("authenticated", "submitted")
            if not alive:
                entry.pop("spawn_wait_since", None)
                if state in ("nickname_taken", "registration_required"):
                    busy_since = entry.get("nick_busy_since")
                    if busy_since is None:
                        busy_since = now
                        entry["nick_busy_since"] = now
                    waited = int(now - busy_since)
                    if waited < NICK_BUSY_WAIT:
                        label = ("ник уже занят на сервере" if state == "nickname_taken"
                                 else "сервер требует регистрацию")
                        entry["spawn_note"] = (f"Ищет спавн {target} — {label}; "
                                               f"повтор через {NICK_BUSY_WAIT - waited} с")
                        continue
                    entry.pop("nick_busy_since", None)
                elif state in ("connection_rejected", "kicked", "auth_password_rejected", "client_update_required"):
                    entry["spawn_note"] = f"Поиск спавна остановлен: сервер отклонил вход ({state})"
                    continue
                await spawn_relog(shared, number, entry, target)
            elif entered and coords is not None:
                entry.pop("spawn_wait_since", None)
                if stations.station_at(coords) == target:
                    entry["spawn_ok_target"] = target
                    entry["spawn_note"] = f"На спавне {target} ✓"
                else:
                    await spawn_relog(shared, number, entry, target)
            else:
                waiting_since = entry.get("spawn_wait_since")
                if waiting_since is None:
                    entry["spawn_wait_since"] = now
                    entry["spawn_note"] = f"Ищет спавн {target} — заходит в игру"
                elif now - waiting_since > STUCK_RELOG_SECONDS:
                    entry.pop("spawn_wait_since", None)
                    entry["spawn_note"] = (f"Ищет спавн {target} — не зашёл за "
                                           f"{STUCK_RELOG_SECONDS} с, перекатываю")
                    await spawn_relog(shared, number, entry, target)
                else:
                    entry["spawn_note"] = (f"Ищет спавн {target} — заходит в игру "
                                           f"({int(now - waiting_since)} с)")
        except Exception as exc:
            logging.getLogger(__name__).warning("Spawn tick failed for #%s: %s",
                                                number, type(exc).__name__)


async def spawn_sync(shared):
    try:
        while shared.get("spawn_target"):
            await spawn_tick(shared)
            await asyncio.sleep(5)
    except OSError:
        logging.getLogger(__name__).warning("Spawn sync stopped: write failed")
    finally:
        shared.pop("spawn_task", None)


def start_spawn_sync(shared):
    task = shared.get("spawn_task")
    if shared.get("spawn_target") and (task is None or task.done()):
        shared["spawn_task"] = asyncio.create_task(spawn_sync(shared))


def normalize_proxy(value):
    if not value.lower().startswith("socks5://"):
        value = "socks5://" + value
    parsed = urlsplit(value)
    ip = IPv4Address(parsed.hostname or "")
    if (not ip.is_global or ip.is_multicast or not parsed.port
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("Invalid public SOCKS5 address")
    return value


PROXY_PER_IP_DEFAULT = 5


def mask_proxy(value):
    """Скрыть логин/пароль прокси для показа в Telegram."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "***"
    if not parsed.hostname or not parsed.port:
        return str(value)
    auth = f"{parsed.username}:***@" if parsed.username else ""
    return f"socks5://{auth}{parsed.hostname}:{parsed.port}"


def proxy_pool():
    raw = load_settings().get("proxy_pool")
    pool = []
    for item in raw if isinstance(raw, list) else []:
        try:
            address = normalize_proxy(str(item))
        except ValueError:
            continue
        if address not in pool:
            pool.append(address)
    return pool


def proxy_pings():
    raw = load_settings().get("proxy_pings")
    return dict(raw) if isinstance(raw, dict) else {}


def proxy_cap():
    try:
        value = int(load_settings().get("proxy_cap") or PROXY_PER_IP_DEFAULT)
    except (TypeError, ValueError):
        value = PROXY_PER_IP_DEFAULT
    return min(50, max(1, value))


def proxy_slots():
    """Выходные IP-слоты: своё соединение первым (до лимита аккаунтов на IP),
    затем все найденные прокси. Выключенный переключатель «Прокси» — только
    прямое соединение; прокси необязательны. Первые аккаунты идут со своего IP
    без прокси, остальные — через найденные адреса пула."""
    if not proxy_enabled():
        return [None]
    return [None] + proxy_pool()


def active_slot_counts(shared):
    counts = {}
    for entry in (shared.get("bots") or {}).values():
        process = entry.get("process")
        if process is None or process.poll() is not None:
            continue
        # Sequential callers may release a confirmed client's slot while it is
        # stopping.  Wave callers keep it until the clean-exit barrier passes.
        if entry.get("story_completed") and not shared.get("story_wave_mode"):
            continue
        ep_ip, _, ep_port = str(entry.get("endpoint") or "").partition(":")
        if ep_ip and ep_port.isdecimal() and brversion.is_direct_only_endpoint(ep_ip, int(ep_port)):
            continue
        key = entry.get("proxy_slot", "__legacy__")
        counts[key] = counts.get(key, 0) + 1
    return counts


def pick_proxy(shared, exclude=()):
    """Слот для следующего бота: сначала прямое соединение (своё IP — первые
    аккаунты без прокси, до лимита), затем наименее загруженный прокси.
    None — мест нет. `exclude` — адреса, уже показавшие себя нерабочими."""
    excluded = set(exclude or ())
    slots = proxy_slots()
    counts = active_slot_counts(shared)
    cap = proxy_cap()
    best = None
    for index, address in enumerate(slots):
        if address in excluded:
            continue
        used = counts.get(address, 0)
        if used >= cap:
            continue
        if address is None:
            return {"index": index, "address": None, "used": used, "label": "напрямую"}
        if best is None or used < counts.get(best[1], 0):
            best = (index, address)
    if best is None:
        return None
    index, address = best
    return {"index": index, "address": address, "used": counts.get(address, 0),
            "label": mask_proxy(address) if address else "напрямую"}


def proxy_udp_ok(url):
    lines = configured_test(url)
    return len(lines) == 4 and all(line.startswith("✅") for line in lines)


async def refresh_free_proxies(shared, progress, count=50):
    """Найти до `count` рабочих SOCKS5-прокси с UDP: перемешать всех кандидатов
    и проверять, пока не наберётся `count` прошедших или пока кандидаты не
    кончатся. Пинг каждого прошедшего показывается, но на выбор не влияет —
    принимается каждый, кто прошёл UDP-проверку. Прошедшие идут в пул и сразу
    используются ботами."""
    previous = ""

    async def edit(text):
        nonlocal previous
        if text == previous:
            return
        previous = text
        try:
            await progress.edit_text(text)
        except TelegramError:
            pass

    try:
        await edit(f"🆓 Проверка прокси (до {count})\n\nЗагружаю списки…")
        source_state = {}
        candidates = await asyncio.to_thread(free_proxies.gather, source_state)
        if not candidates:
            await edit("🆓 Проверка прокси\n\nСписки недоступны, локальное зерно пусто.")
            return
        if source_state.get("live"):
            origin = (f"Открытые списки: {source_state['live']} адресов "
                      f"({source_state.get('sources_ok', 0)}/{len(free_proxies.SOURCES)} ответили) "
                      f"+ зерно {source_state.get('seed', 0)}")
        else:
            origin = (f"Открытые списки не ответили — только зерно: "
                      f"{source_state.get('seed', 0)} адресов")
        await edit(f"🆓 Проверка прокси (до {count})\n\n{origin}\n"
                   f"Кандидатов в пуле: {len(candidates)} (перемешаны — каждый прогон другие адреса)\n"
                   f"Ищу до {count} прокси с рабочим UDP — проверяю кандидатов по очереди, "
                   f"пинг не влияет на выбор…")
        state = {"done": 0, "total": 0, "passed": []}
        worker = asyncio.create_task(asyncio.to_thread(
            free_proxies.verify, candidates, proxy_udp_ok, state, None, None, count))
        while not worker.done():
            await asyncio.sleep(2.0)
            await edit(f"🆓 Проверка прокси (до {count})\n\nПроверено {state['done']} из {state['total']}\n"
                       f"Прошли UDP: {len(state['passed'])}")
        passed = await worker
        passed.sort(key=lambda item: item[1])
        existing = proxy_pool()
        pings = proxy_pings()
        added = []
        for address, ping_ms in passed:
            normalized = normalize_proxy(address)
            pings[normalized] = ping_ms
            if normalized not in existing and normalized not in added:
                added.append(normalized)
        if added or passed:
            save_settings(proxy_pool=existing + added, proxy_pings=pings)
        note = (f"Добавлено в пул: {len(added)}." if added
                else "Новых рабочих адресов нет — пул не изменён.")
        rows = [f"{index}. {mask_proxy(address)} — {ping_ms} мс"
                for index, (address, ping_ms) in enumerate(passed[:15], 1)]
        if len(passed) > 15:
            rows.append(f"… ещё {len(passed) - 15}")
        listing = "\n".join(rows) or "— ни один не прошёл —"
        tail = ("Боты идут через все найденные прокси." if proxy_enabled()
                else "Чтобы боты пошли через прокси, включи переключатель «Прокси» в настройках.")
        await edit(f"🆓 Проверка прокси (до {count})\n\nПроверено: {state['done']} из {state['total']}\n"
                   f"Прошли UDP: {len(passed)}\n{note}\n\nПинг прошедших:\n{listing}\n\n{tail}")
    except OSError:
        await edit("🆓 Проверка прокси\n\nНе удалось загрузить списки.")
    finally:
        shared.pop("proxy_free_running", None)


async def start_proxy_refresh(update, context, count):
    count = min(200, max(1, int(count)))
    if context.bot_data.get("proxy_free_running"):
        await show_screen(update, "Проверка уже выполняется.", reply_markup=keyboard([[("↩ Настройки", "settings")]]))
        return
    context.user_data.clear()
    context.bot_data["proxy_free_running"] = True
    progress = await update.effective_chat.send_message(
        f"🆓 Проверка прокси (до {count})\n\nЗагружаю списки…")
    asyncio.create_task(refresh_free_proxies(context.bot_data, progress, count))


async def recheck_pool(shared, progress):
    """Перепроверить весь пул: UDP-ASSOCIATE + пинг каждого адреса."""
    previous = ""

    async def edit(text):
        nonlocal previous
        if text == previous:
            return
        previous = text
        try:
            await progress.edit_text(text)
        except TelegramError:
            pass

    try:
        pool = proxy_pool()
        bare = [address.split("://", 1)[-1] for address in pool]
        state = {"done": 0, "total": 0, "passed": []}
        worker = asyncio.create_task(asyncio.to_thread(
            free_proxies.verify, bare, proxy_udp_ok, state))
        while not worker.done():
            await asyncio.sleep(2.0)
            await edit(f"🔍 Проверка пула\n\nПроверено {state['done']} из {state['total']}")
        passed = await worker
        pings = {}
        rows = []
        for bare_address, ping_ms in sorted(passed, key=lambda item: item[1]):
            address = normalize_proxy(bare_address)
            pings[address] = ping_ms
            rows.append(f"✅ {mask_proxy(address)} — {ping_ms} мс")
        for address in pool:
            if address not in pings:
                rows.append(f"❌ {mask_proxy(address)} — не прошёл")
        save_settings(proxy_pings=pings)
        tail = f"\n… ещё {len(rows) - 25}" if len(rows) > 25 else ""
        await edit(f"🔍 Проверка пула\n\nПроверено: {len(pool)}, прошли: {len(pings)}\n\n"
                   + "\n".join(rows[:25]) + tail + "\n\nПинг обновлён.")
    except OSError:
        await edit("🔍 Проверка пула\n\nСетевая ошибка.")
    finally:
        shared.pop("proxy_free_running", None)


async def show_settings(update, context, toggle=False,
                        auto_upgrade_toggle=False, cap_delta=0):
    context.user_data.clear()
    enabled = proxy_enabled()
    message = "⚙️ Настройки"

    auto_upgrade = auto_upgrade_enabled()

    if auto_upgrade_toggle:
        try:
            save_settings(auto_upgrade=not auto_upgrade)
            auto_upgrade = not auto_upgrade
        except OSError:
            message += "\nНе удалось сохранить настройки."
    if toggle:
        try:
            save_proxy(not enabled)
            enabled = not enabled
        except OSError:
            message += "\nНе удалось сохранить настройки."
    if cap_delta:
        try:
            save_settings(proxy_cap=min(50, max(1, proxy_cap() + cap_delta)))
        except OSError:
            message += "\nНе удалось сохранить настройки."
    pool = proxy_pool()
    cap = proxy_cap()
    message += "\nПрокси: " + ("включён — первые аккаунты со своего IP, остальные через найденные прокси" if enabled
                               else "выключен — боты идут напрямую")
    if enabled and not pool:
        message += "\nПул пуст: первые аккаунты пойдут со своего IP, дальше нужен «🆓 Найти прокси»."
    pings = proxy_pings()
    if pool:
        fastest = min(pool, key=lambda address: pings.get(address, 10 ** 9))
        ping_note = (f", быстрый — {mask_proxy(fastest)} ({pings[fastest]} мс)"
                     if fastest in pings else "")
        message += f"\nНайдено прокси: {len(pool)}{ping_note}"
    else:
        message += "\nНайдено прокси: 0"
    message += f"\nЛимит аккаунтов на IP: {cap}"
    message += (f" — свои {cap} без прокси + {len(pool)} прокси × {cap}" if pool
                else f" — свои {cap} без прокси")
    message += "\nАвтопрокачка (ЗБТ): " + (
        "включена — VIP Silver 365д + прокачка до 3 ур." if auto_upgrade else "выключена"
    )

    manual_version = brversion.override_value()
    message += "\nВерсия клиента (4 сервера): " + (f"вручную: {manual_version}" if manual_version
                                                   else "авто (brvercheck cbt2)")
    message += "\nИзменение применяется к следующему запуску, текущие подключения не меняются."
    markup = keyboard([
        [("Прокси: " + ("🟢 ВКЛ" if enabled else "⚪ ВЫКЛ"), "settings:proxy")],
        [("🆓 Найти прокси", "settings:proxy_free"), ("🔍 Проверить пул", "settings:proxy_check")],
        [("🗑 Очистить пул", "settings:proxy_clear")],
        [("➖ Лимит", "settings:cap:-1"), (f"Лимит: {cap}", "settings:cap:0"), ("➕ Лимит", "settings:cap:1")],
        [("Автопрокачка: " + ("🟢 ВКЛ" if auto_upgrade else "⚪ ВЫКЛ"), "settings:auto_upgrade")],

        [("🧩 Версия клиента", "settings:version")],
        [("📝 Тексты", "settings:texts")],
        [("↩ Назад", "menu")],
    ])
    await show_screen(update, message, reply_markup=markup)


def menu():
    return keyboard([
        [("👴 Квесты Дяди Славы", "mode:slava")],
        [("🔑 SLAVA REG · свои аккаунты", "mode:slava_reg")],
        [("🔓 HACKING · подбор пароля", "mode:hacking")],
        [("👤 Аккаунты", "section:accounts"), ("🧪 Тесты", "section:tests")],
        [("📊 Статус", "status"), ("⏹ Остановить всех", "stop")],
        [("Промо-М67", "promo"), ("♾ Безлимит", "unlimited")],
        [("📈 Ресурсы хостинга", "resources"), ("⚙️ Настройки", "settings")],
    ])


async def show_section(update, context, section):
    back = [("↩ Меню", "menu")]
    if section == "accounts":
        await show_screen(
            update,
            "👤 Аккаунты\n\n"
            "👤 Существующий аккаунт — вход по паролю, один клиент.\n"
            "🤖 Авто — новые аккаунты с автоматической генерацией ников и паролей.\n"
            "🏎 New Dodge — автофарм Dodge SRT Tomahawk на CBT2 (80.66.82.19:7030, 5 потоков).",
            reply_markup=keyboard([
                [("👤 Существующий аккаунт", "mode:existing"), ("🤖 Авто", "mode:auto")],
                [("🏎 New Dodge", "dodge:menu")],
                back,
            ]),
        )

    else:
        await show_screen(
            update,
            "🧪 Тесты\n\n"
            "Проверочные запуски на 1 новом аккаунте с пошаговым логом и выгрузкой JSON-отчёта:\n\n"
            "👴 Тест Дяди Славы — один клиент на тестовом сервере с отчётом по этапам.\n"
            "💎 Тест автопрокачки CBT2 — проверка пропуска обучения (/stopq), покупки и активации "
            "VIP Silver 365д и прокачки до 3 уровня через «Кейс Бомжа» с подробным логом каждого "
            "шага и точным указанием момента сбоя.\n"
            "🏦 Тест перевода ЗБТ 2 — один аккаунт/один поток: прокачка до 3 уровня, конвертация BC, "
            "маршрут к банкомату вокзала Нижегородск и перевод ровно 888 888 ₽ на счёт №1.",
            reply_markup=keyboard([
                [("👴 Тест Дяди Славы", "test:slava")],
                [("💎 Тест автопрокачки CBT2", "test:cbt2_upgrade")],
                [("🏦 Перевод 888 888 ₽ · ЗБТ 2", "test:cbt2_transfer")],
                back,
            ]),
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update) or update.effective_chat is None or update.effective_chat.type != "private":
        return
    context.user_data.clear()
    await show_screen(update, "🤖 Bbot\n\nВыберите раздел:\n"
                              "👤 Аккаунты — вход и новые аккаунты\n"
                              "👴 Квесты Дяди Славы — новые аккаунты волнами по 5 после сюжета\n"
                              "🔑 SLAVA REG — список своих аккаунтов одним сообщением: Name_Surname: пароль\n"
                              "🔓 HACKING — до 50 ников волнами по 5, пароли 123123 / 123456 / qwerty\n"
                              "🧪 Тесты — проверочные запуски\n"
                              "Промо-М67 — награды по промокоду за одну партию\n"
                              "♾ Безлимит — те же награды партиями по 5, пока не нажмёшь «Стоп»\n"
                              "📊 Статус — управление запущенными ботами", reply_markup=menu())


def slava_limit():
    """Return the optional host cap; ``None`` means no fixed account limit."""
    return max_bots() if "BOT_MAX" in os.environ else None


def count_within_limit(count, limit):
    return isinstance(count, int) and count >= 1 and (limit is None or count <= limit)


async def begin_mode(update, context, mode):
    if running(context):
        await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
        return
    context.user_data.clear()
    if mode == "slava":
        context.user_data.update(step="slava_endpoint", mode=mode)
        await show_screen(update, "👴 Квесты Дяди Славы\nОтправьте IPv4 и порт сервера одним сообщением "
                          "в формате IP:порт. Используйте сервер, где разрешены боты.",
                          reply_markup=keyboard([[("↩ Отмена", "menu")]]))
        return
    if mode == "slava_reg":
        context.user_data.update(step="slava_reg_endpoint", mode=mode, accounts=[])
        await show_screen(update, "🔑 SLAVA REG\nВведите IP:порт сервера, где уже есть ваши аккаунты.\n"
                          "После входа бот определит спавн, подойдёт к Дяде Славе и начнёт сюжет. "
                          "В игре одновременно до 5 аккаунтов в порядке списка: как только бот получит "
                          "20 000 ₽ за сюжет, он отключится от сервера, и сразу зайдёт следующий.",
                          reply_markup=keyboard([[("↩ Отмена", "menu")]]))
        return
    if mode == "hacking":
        context.user_data.update(step="hacking_endpoint", mode=mode, nicks=[])
        await show_screen(update,
                          "🔓 HACKING\n\n"
                          "1) Отправьте IP:порт сервера (например, 80.66.82.19:7030).\n"
                          f"2) Затем до {HACKING_MAX_NICKS} ников (Nick_Name) — одним сообщением по одному "
                          "в строке или по одному с кнопкой «▶ Запустить».\n\n"
                          f"Для каждого ника бот пробует пароли {', '.join(HACKING_PASSWORDS)} по порядку. "
                          f"Ники заходят волнами по {HACKING_WAVE_SIZE}; если бот сумел войти, "
                          "он пишет в чат, что бот в игре.",
                          reply_markup=keyboard([[("↩ Отмена", "menu")]]))
        return
    if mode == "promo":
        context.user_data.update(step="ip", mode=mode)
        await show_screen(update, "Промо-М67\nВведите публичный IP игрового сервера или IP:порт.",
                          reply_markup=keyboard([[("↩ Отмена", "menu")]]))
        return
    if mode == "unlimited":
        limit = promo_batch_limit()
        context.user_data.update(step="ip", mode=mode, count=limit)
        await show_screen(
            update,
            "♾ Безлимит · Промо-М67\nВведите публичный IP игрового сервера или IP:порт.\n\n"
            f"Каждая партия — {limit} новых аккаунтов с другими никами: они заходят по одному "
            f"с разрывом {bot_launch_gap_sec()} сек., следующая партия начинается только после "
            "наград текущей. Ничего вводить больше не нужно: цикл идёт, пока не нажмёшь "
            "«⏹ Остановить всех» (или /stop).",
            reply_markup=keyboard([[("↩ Отмена", "menu")]]),
        )
        return
    if mode == "existing":
        context.user_data.update(step="ip", mode=mode, count=1, accounts=[])
        await show_screen(update, "Введите IP-адрес игрового сервера:", reply_markup=keyboard([[("↩ Отмена", "menu")]]))
        return
    context.user_data.update(step="count", mode=mode)
    limit = max_bots()
    await show_screen(update,
        f"Введите количество аккаунтов числом от 1 до {limit} обычным сообщением:",
        reply_markup=keyboard([[("↩ Назад", "menu")]]),
    )


async def set_count(update, context, value):
    data = context.user_data
    mode = data.get("mode")
    if (mode, data.get("step")) not in (("auto", "count"), ("promo", "promo_count")):
        return
    limit = promo_batch_limit() if mode == "promo" else max_bots()
    if not value.isascii() or not value.isdecimal() or len(value) > len(str(limit)) or not 1 <= int(value) <= limit:
        await show_screen(update, f"Введите целое число от 1 до {limit}:")
        return
    data.update(count=int(value), accounts=[])
    if mode == "promo":
        await advance_after_port(update, context)
        return
    data["step"] = "ip"
    await show_screen(update, "Введите IP-адрес игрового сервера (например, 80.66.82.51):", reply_markup=keyboard([[("↩ Отмена", "menu")]]))


NICK_PATTERN = r"[A-Za-z]+_[A-Za-z]+"
NICK_MAX_LEN = 32  # the game accepts long names (Destructiv_Destructiv = 21)


def parse_nick_lines(value):
    """Unique Name_Surname nicks in order. Returns (nicks, bad_token)."""
    nicks, seen = [], set()
    for line in str(value or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if len(line) > NICK_MAX_LEN or not re.fullmatch(NICK_PATTERN, line):
            return [], line
        key = line.casefold()
        if key not in seen:
            seen.add(key)
            nicks.append(line)
    return nicks, None


def nick_tokens(text):
    """Nick candidates from a JSON document or plain text.

    JSON list of strings/objects, JSON object with a nick list under any key,
    or a {nick: anything} mapping — all work; strings are split on whitespace,
    so «Nick_A\\n\\nNick_B» layouts are fine. Non-JSON content is read as
    plain lines.
    """
    tokens = []

    def take(value):
        if isinstance(value, str):
            tokens.extend(value.split())
        elif isinstance(value, list):
            for item in value:
                take(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                if re.fullmatch(NICK_PATTERN, str(key)):
                    tokens.append(str(key))
                elif isinstance(item, (list, dict)):
                    take(item)
                elif isinstance(item, str):
                    tokens.extend(item.split())

    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if data is not None:
        take(data)
    else:
        tokens.extend(str(text).split())
    return tokens


async def receive_slava(update, context, value):
    data = context.user_data
    back = keyboard([[("↩ Отмена", "menu")]])
    limit = slava_limit()
    if data["step"] == "slava_endpoint":
        try:
            ip, port = parse_server_endpoint(value)
            if port is None:
                raise ValueError
        except ValueError:
            await show_screen(update, "Нужны публичный IPv4 и порт от 1 до 65535 в формате IP:порт.",
                              reply_markup=back)
            return
        data.update(ip=ip, port=port, step="slava_count")
        count_hint = f"от 1 до {limit}" if limit is not None else "положительное целое число"
        await show_screen(update, f"Сервер {ip}:{port}\nВведите количество аккаунтов: {count_hint}. "
                          "Ники будут случайными. Аккаунты зайдут волнами до 5: следующая волна начнётся "
                          "только после полной цепочки и завершения с кодом 0 каждого участника предыдущей.", reply_markup=back)
        return
    try:
        count = int(value)
    except (TypeError, ValueError):
        count = 0
    if (not str(value or "").isascii() or not str(value or "").isdecimal()
            or not count_within_limit(count, limit)):
        if limit is None:
            await show_screen(update, "Введите положительное целое число аккаунтов.", reply_markup=back)
        else:
            await show_screen(update, f"Введите целое число от 1 до {limit}.", reply_markup=back)
        return
    data.update(count=count, accounts=[])
    await advance_after_port(update, context)


SLAVA_REG_STEPS = ("slava_reg_endpoint", "slava_reg_list")
SLAVA_REG_ACCOUNT_TIMEOUT_SEC = 90 * 60  # per account; unconfirmed completion stops the whole queue
SLAVA_REG_POLL_SEC = 1


SLAVA_REG_LINE = re.compile(r"([^:\s]+)\s*(?::|\s)\s*(.*)")


def parse_slava_reg_list(text, limit):
    """Parse «Name_Surname: пароль» lines. Returns (pairs, error); errors never echo a password.

    The nick ends at the first ':' or space; everything after it is the password, so passwords may contain ':'.
    """
    pairs, seen = [], set()
    for number, raw_line in enumerate(str(text or "").splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        match = SLAVA_REG_LINE.fullmatch(line)
        if match is None:
            return [], f"Строка {number}: нужен формат Name_Surname: пароль."
        nick, password = match.group(1), match.group(2).strip()
        if len(nick) > NICK_MAX_LEN or not re.fullmatch(NICK_PATTERN, nick):
            return [], f"Строка {number}: ник должен быть в формате Name_Surname (до {NICK_MAX_LEN} символов)."
        if not password or len(password) > 128:
            return [], f"Строка {number}: после ника укажите пароль (до 128 символов), через «:» или пробел."
        if nick.casefold() in seen:
            return [], f"Строка {number}: ник {nick} уже есть в списке."
        seen.add(nick.casefold())
        pairs.append((nick, password))
    if not pairs:
        return [], "Список пуст. Отправьте строки вида Name_Surname: пароль."
    if limit is not None and len(pairs) > limit:
        return [], f"В списке {len(pairs)} аккаунтов, а за один запуск можно не больше {limit}. Разбейте на части."
    return pairs, None


async def receive_slava_reg(update, context, value, raw):
    """SLAVA REG: IP:port, then one message with «Name_Surname: пароль» per existing account."""
    data = context.user_data
    back = keyboard([[("↩ Отмена", "menu")]])
    limit = slava_limit()
    if data["step"] == "slava_reg_endpoint":
        try:
            ip, port = parse_server_endpoint(value)
        except AddressValueError:
            await show_screen(update, "Нужен публичный IPv4 и порт в формате IP:порт (например, 80.66.82.19:7030).",
                              reply_markup=back)
            return
        except ValueError:
            await show_screen(update, "Порт должен быть от 1 до 65535. Формат: IP:порт.", reply_markup=back)
            return
        if port is None:
            await show_screen(update, "Укажите IP и порт одним сообщением через двоеточие, например 80.66.82.19:7030.",
                              reply_markup=back)
            return
        data.update(ip=ip, port=port, step="slava_reg_list", accounts=[])
        limit_hint = f"Можно до {limit} аккаунтов." if limit is not None else "Фиксированного лимита на число аккаунтов нет."
        await show_screen(update, f"🔑 SLAVA REG · сервер {ip}:{port}\n"
                          f"Отправьте список аккаунтов одним сообщением, по одному в строке:\n"
                          f"Name_Surname: пароль\n"
                          f"{limit_hint} В игре одновременно до 5 ботов в порядке списка: получивший "
                          f"20 000 ₽ отключается от сервера, и сразу заходит следующий.", reply_markup=back)
        return
    # The list contains passwords: remove the message whatever the outcome.
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass
    pairs, error = parse_slava_reg_list(raw, limit)
    if error:
        await update.effective_chat.send_message(error + "\nОтправьте список заново.")
        return
    data.update(accounts=pairs, count=len(pairs))
    await launch_accounts(update, context)


def parse_server_endpoint(value):
    host_part, sep, port_part = str(value or "").strip().partition(":")
    ip = IPv4Address(host_part.strip())
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise AddressValueError()
    if not sep:
        return str(ip), None
    port_text = port_part.strip()
    if not port_text.isascii() or not port_text.isdecimal() or len(port_text) > 5 or not 1 <= int(port_text) <= 65535:
        raise ValueError("Invalid port")
    return str(ip), int(port_text)


def hacking_nicks_keyboard(count):
    rows = []
    if count:
        rows.append([("▶ Запустить", "hacking:start")])
    rows.append([("↩ Отмена", "menu")])
    return keyboard(rows)


async def receive_hacking_endpoint(update, context, value):
    """HACKING step 1: public IPv4 and port in one message."""
    data = context.user_data
    back = keyboard([[("↩ Отмена", "menu")]])
    try:
        ip, port = parse_server_endpoint(value)
    except AddressValueError:
        await show_screen(update,
                          "Нужен публичный IPv4 и порт в формате IP:порт (например, 80.66.82.19:7030).",
                          reply_markup=back)
        return
    except ValueError:
        await show_screen(update, "Порт должен быть от 1 до 65535. Формат: IP:порт.", reply_markup=back)
        return
    if port is None:
        await show_screen(update,
                          "Укажите IP и порт одним сообщением через двоеточие, например 80.66.82.19:7030.",
                          reply_markup=back)
        return
    data.update(ip=ip, port=port, step="hacking_nicks", nicks=[])
    await show_screen(update,
                      f"🔓 HACKING · сервер {ip}:{port}\n\n"
                      f"2) Отправьте до {HACKING_MAX_NICKS} ников одним сообщением "
                      "(по одному в строке) или добавляйте по одному и нажмите «▶ Запустить».\n"
                      f"Пароли по порядку: {', '.join(HACKING_PASSWORDS)}. Волны по {HACKING_WAVE_SIZE}.",
                      reply_markup=hacking_nicks_keyboard(0))


async def receive_hacking_nicks(update, context, raw):
    """HACKING step 2: list of nicks at once, or one nick at a time."""
    data = context.user_data
    nicks, error = parse_hacking_nicks(raw)
    if error:
        await show_screen(update, "🔓 HACKING\n" + error + "\nОтправьте список заново.",
                          reply_markup=hacking_nicks_keyboard(len(data.get("nicks", []))))
        return
    if len(nicks) > 1:
        await launch_hacking(update, context, nicks)
        return
    existing = data.setdefault("nicks", [])
    nick = nicks[0]
    if nick.casefold() in {item.casefold() for item in existing}:
        await show_screen(update,
                          f"Ник {nick} уже есть в списке. Добавьте другой или нажмите «▶ Запустить».",
                          reply_markup=hacking_nicks_keyboard(len(existing)))
        return
    if len(existing) >= HACKING_MAX_NICKS:
        await show_screen(update,
                          f"Достигнут лимит {HACKING_MAX_NICKS} ников. Нажмите «▶ Запустить».",
                          reply_markup=hacking_nicks_keyboard(len(existing)))
        return
    existing.append(nick)
    if len(existing) >= HACKING_MAX_NICKS:
        await launch_hacking(update, context, list(existing))
        return
    await show_screen(update,
                      f"🔓 HACKING · сервер {data['ip']}:{data['port']}\n"
                      f"Ников в списке: {len(existing)}/{HACKING_MAX_NICKS}. Последний: {nick}\n"
                      "Пришлите ещё ник или нажмите «▶ Запустить».",
                      reply_markup=hacking_nicks_keyboard(len(existing)))


async def launch_hacking(update, context, nicks):
    """Start the HACKING runner in the shared launch_task slot."""
    data = context.user_data
    ip, port = data["ip"], data["port"]
    if running(context):
        data.clear()
        await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
        return
    shared = context.bot_data
    stop_messages(shared)
    shared.setdefault("bots", {}).clear()
    shared["batch"] = secrets.token_hex(4)
    shared.update(
        batch_total=len(nicks),
        batch_attempted=0,
        batch_pending_count=len(nicks),
        batch_connecting_count=0,
        batch_queue_settled=False,
        stop_launch=False,
        auto_proxy_refreshes=0,
        story_wave_mode=False,
    )
    data.clear()
    names = "\n".join(f"{i}. {nick}" for i, nick in enumerate(nicks, 1))
    await show_screen(update,
                      f"🔓 HACKING · {ip}:{port}\n"
                      f"В очереди {len(nicks)} ников, волнами по {HACKING_WAVE_SIZE}.\n"
                      f"Пароли: {', '.join(HACKING_PASSWORDS)}. "
                      "При успешном входе напишу в этот чат, что бот в игре.\n\n"
                      f"{names}",
                      reply_markup=menu())
    progress = await update.effective_chat.send_message(
        "📡 HACKING · Статус подключений\n\nПодготовка запуска\n\n" + batch_summary(shared)
    )

    async def publish(header, *, force=True):
        text = "📡 HACKING · Статус подключений\n\n" + header + "\n\n" + batch_summary(shared)
        try:
            await progress.edit_text(text)
        except RetryAfter as exc:
            await asyncio.sleep(min(30.0, max(1.0, float(getattr(exc, "retry_after", 3.0) or 3.0))))
        except TelegramError:
            pass

    proxy_lock = asyncio.Lock()
    failed_proxies = set()

    async def resolve_proxy():
        if brversion.is_direct_only_endpoint(ip, port) or not proxy_enabled():
            return {"address": None, "slot": 0, "label": "напрямую"}
        async with proxy_lock:
            for _ in range(5):
                slot = pick_proxy(shared, exclude=failed_proxies)
                if slot is None:
                    return None
                address = slot["address"]
                if address is None:
                    return {"address": None, "slot": slot["index"], "label": "напрямую"}
                ok = False
                for _ in (1, 2):
                    results = await asyncio.to_thread(configured_test, address)
                    if len(results) == 4 and all(line.startswith("✅") for line in results):
                        ok = True
                        break
                if ok:
                    return {"address": address, "slot": slot["index"],
                            "label": slot.get("label", "напрямую")}
                failed_proxies.add(address)
        return None

    def resource_ok():
        snapshot = resource_snapshot(shared)
        return snapshot is None or snapshot[-1] != 0

    shared["launch_task"] = asyncio.create_task(run_hacking(
        shared=shared, chat=update.effective_chat, nicks=nicks, ip=ip, port=port,
        publish=publish, launch=rakbot.launch, read_state_info=read_state_info,
        stop_process=stop_process, resolve_proxy=resolve_proxy, resource_ok=resource_ok,
    ))


async def advance_after_port(update, context):
    data = context.user_data
    if data["mode"] == "unlimited":
        # «Безлимит» никогда не спрашивает количество: размер партии берётся из BOT_MAX.
        data["count"] = promo_batch_limit()
        data["accounts"] = []
    if data["mode"] == "promo" and "count" not in data:
        data["step"] = "promo_count"
        limit = promo_batch_limit()
        await show_screen(
            update, f"Сервер {data['ip']}:{data['port']}\nВведите количество аккаунтов от 1 до {limit}.",
            reply_markup=keyboard([[("↩ Отмена", "menu")]]),
        )
        return
    if data["mode"] in ("promo", "unlimited"):
        # RP «Name_Surname» nicknames nobody has on the server right now.
        try:
            nicks = await asyncio.to_thread(promo_batch_nicks, data["ip"], data["port"], data["count"])
        except ValueError as exc:
            await show_screen(update, str(exc), reply_markup=menu())
            return
        data["accounts"] = [(nick, None) for nick in nicks]
        await launch_accounts(update, context)
        return
    if data["mode"] in ("auto", "slava"):
        if data["mode"] == "slava":
            choose_nick = rakbot.random_story_nick
        else:
            def choose_nick(ip, port, used):
                return rakbot.random_nick(ip, port, used, busy=online_nicks(ip, port))
        used = set()
        accounts = []
        try:
            for _ in range(data["count"]):
                nick = await asyncio.to_thread(choose_nick, data["ip"], data["port"], used)
                used.add(nick.casefold())
                accounts.append((nick, None))
        except ValueError as exc:
            await show_screen(update, str(exc), reply_markup=menu())
            return
        data["accounts"] = accounts
        await launch_accounts(update, context)

    else:
        data["step"] = "nick"
        await show_screen(update, "Введите ник аккаунта (Name_Surname):")


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update) or update.effective_chat is None or update.effective_chat.type != "private":
        return
    value = update.message.text.strip()
    data = context.user_data

    if data.get("step") in ("slava_endpoint", "slava_count"):
        await receive_slava(update, context, value)
    elif data.get("step") in SLAVA_REG_STEPS:
        await receive_slava_reg(update, context, value, update.effective_message.text)
    elif data.get("step") == "hacking_endpoint":
        await receive_hacking_endpoint(update, context, value)
    elif data.get("step") == "hacking_nicks":
        await receive_hacking_nicks(update, context, update.effective_message.text)
    elif data.get("step") == "proxy_count":
        if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 200:
            await show_screen(update, "Введи целое число от 1 до 200:")
            return
        await start_proxy_refresh(update, context, int(value))
    elif data.get("step") == "version":
        try:
            brversion.set_override(value)
        except (ValueError, OSError):
            await show_screen(update, "Введите целое число от 1000 до 999999 (код версии) или «auto»:",
                              reply_markup=keyboard([[("↩ Назад", "settings")]]))
            return
        data["step"] = None
        await show_settings(update, context)
    elif data.get("step") in ("message_texts", "message_interval"):
        await receive_message_settings(update, context, value)
    elif data.get("step") == "control_input":
        await receive_control(update, context, value)
    elif data.get("step") in ("manage_follow", "manage_repeat", "manage_spawn"):
        await receive_manage(update, context, value)
    elif data.get("step") in ("count", "promo_count"):
        await set_count(update, context, value)
    elif data.get("step") == "cbt2_test_endpoint":
        try:
            ip, port = parse_server_endpoint(value)
        except AddressValueError:
            await show_screen(
                update,
                "Введите корректный IP:порт тестового сервера (например, 80.66.82.19:7030):",
                reply_markup=keyboard([[("↩ К тестам", "section:tests")]]),
            )
            return
        except ValueError:
            await show_screen(
                update,
                "Укажите порт от 1 до 65535 в формате IP:порт (например, 80.66.82.19:7030):",
                reply_markup=keyboard([[("↩ К тестам", "section:tests")]]),
            )
            return
        if port is None:
            await show_screen(
                update,
                "Укажите сразу IP и порт через двоеточие (например, 80.66.82.19:7030):",
                reply_markup=keyboard([[("↩ К тестам", "section:tests")]]),
            )
            return
        await start_cbt2_upgrade_test(update, context, ip, port)
    elif data.get("step") == "ip":
        try:
            ip, port = parse_server_endpoint(value)
        except AddressValueError:
            await show_screen(update, "Введите корректный публичный IPv4-адрес (или IP:порт, например 80.66.82.19:7030):")
            return
        except ValueError:
            await show_screen(update, "Порт должен быть целым числом от 1 до 65535. Введите IP или IP:порт:")
            return
        data["ip"] = ip
        if port is not None:
            data["port"] = port
            await advance_after_port(update, context)
            return
        data["step"] = "port"
        await show_screen(update, "Введите порт игрового сервера (например, 5125 или 7030):")
    elif data.get("step") == "port":
        if not value.isascii() or not value.isdecimal() or len(value) > 5 or not 1 <= int(value) <= 65535:
            await show_screen(update, "Порт должен быть целым числом от 1 до 65535. Попробуйте ещё раз:")
            return
        data["port"] = int(value)
        await advance_after_port(update, context)
    elif data.get("step") == "nick":
        if len(value) > NICK_MAX_LEN or not re.fullmatch(NICK_PATTERN, value):
            await show_screen(update, f"Введите ник в формате Name_Surname, до {NICK_MAX_LEN} символов:")
            return
        if value.casefold() in {nick.casefold() for nick, _ in data["accounts"]}:
            await show_screen(update, "Этот ник уже выбран. Введите другой ник:")
            return
        data["pending_nick"] = value

        data["step"] = "password"
        rows = [[("↩ Отмена", "menu")]]
        if rakbot.profile_path(data["ip"], data["port"], value).is_file():
            rows.insert(0, [("Использовать сохранённый пароль", "saved")])
        await show_screen(update, "Введите пароль аккаунта. Сообщение будет удалено по возможности, но Telegram не является защищённым хранилищем паролей.", reply_markup=keyboard(rows))
    elif data.get("step") == "password":
        password = update.effective_message.text
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
        if not password or len(password) > 128:
            await update.effective_chat.send_message("Введите непустой пароль длиной не более 128 символов:")
            return
        await accept_password(update, context, password)
    else:
        await show_screen(update, "Выберите действие:", reply_markup=menu())


async def accept_password(update, context, password):
    data = context.user_data
    data["accounts"].append((data.pop("pending_nick"), password))
    await launch_accounts(update, context)


async def launch_accounts(update, context):
    data = context.user_data
    slava_reg = data["mode"] == "slava_reg"
    tutorial = data["mode"] in ("slava", "slava_reg")
    unlimited = data["mode"] == "unlimited"
    promo_batch = data["mode"] in ("promo", "unlimited")
    if (tutorial or promo_batch) and update.effective_chat.type != "private":
        return
    limit = slava_limit() if tutorial else (promo_batch_limit() if promo_batch else max_bots())
    if unlimited and data["count"] != limit:
        data["count"] = limit
    if (running(context) or not count_within_limit(data["count"], limit)
            or len(data["accounts"]) != data["count"]):
        data.clear()
        await show_screen(update, "Запуск недоступен. Проверьте лимит и остановите текущие процессы.", reply_markup=menu())
        return
    direct_only = brversion.is_direct_only_endpoint(data["ip"], data["port"])
    use_proxy = proxy_enabled() and not direct_only
    proxy_warn = ""
    if use_proxy and not proxy_pool() and data["count"] > proxy_cap():
        proxy_warn = (f"\n⚠️ Пул прокси пуст: первые {proxy_cap()} аккаунтов пойдут со своего IP, "
                      "остальные не запустятся. Нажми «🆓 Найти прокси» в настройках.")
    entries = bots(context)
    if unlimited:
        await wait_batch_off(context.bot_data)
    stop_messages(context.bot_data)
    entries.clear()
    context.bot_data["batch"] = secrets.token_hex(4)
    accounts = data.pop("accounts")
    count, ip, port, mode = data["count"], data["ip"], data["port"], data["mode"]
    if promo_batch:
        accounts = [(nick, PROMO_PASSWORD) for nick, _ in accounts]
    if slava_reg:
        # Existing accounts log in with their own password; the quest never registers them.
        mode = "existing"
    elif tutorial or promo_batch:
        mode = "auto"
    data.clear()
    shared = context.bot_data
    shared.update(
        batch_total=count,
        batch_attempted=0,
        batch_pending_count=len(accounts),
        batch_connecting_count=0,
        batch_queue_settled=(len(accounts) == 0),
        stop_launch=False,
        auto_proxy_refreshes=0,
    )
    if slava_reg:
        names = "\n".join(f"{i}. {nick}" for i, (nick, _) in enumerate(accounts, 1))
        message = (f"🔑 SLAVA REG · {ip}:{port}\nВ очереди {count} существующих аккаунтов\n"
                   "В игре до 5 одновременно по очереди: получивший 20 000 ₽ отключается, сразу заходит следующий\n"
                   f"{names}")
    elif tutorial:
        names = "\n".join(f"{i}. {nick}" for i, (nick, _) in enumerate(accounts, 1))
        message = (f"👴 Квесты Дяди Славы · {ip}:{port}\nВ очереди {count}\n"
                   "Заходят волнами до 5; следующая волна ждёт полную цепочку и завершение с кодом 0 каждого участника\n"
                   f"{names}")
    elif unlimited:
        message = (f"♾ Безлимит · Промо-М67 · {ip}:{port}\nПартия 1: {count} новых аккаунтов "
                   f"заходят по одному с разрывом {bot_launch_gap_sec()} сек. "
                   "rewards.json приходит после каждой партии и содержит уже все аккаунты "
                   "с наградами за весь запуск, партиями идут другие ники. "
                   "Ничего вводить не нужно — цикл длится до «⏹ Остановить всех».")
    elif promo_batch:
        message = f"Промо-М67 · {ip}:{port}\nВ очереди {count}. Награды придут в rewards.json."
    else:
        message = "🚀 Запуск начат. Следите за отдельным сообщением очереди или откройте статус."
    await show_screen(update, message + proxy_warn, reply_markup=menu())
    progress = await update.effective_chat.send_message(
        "📡 Статус подключений\n\nПодготовка запуска\n\n" + batch_summary(shared)
    )
    promo_nicks = [nick for nick, _ in accounts] if promo_batch else []
    if unlimited:
        # The first batch is started by the loop itself, so every next batch repeats it.
        shared["promo_task"] = shared["promo_loop"] = context.application.create_task(
            run_promo_unlimited(update.effective_chat, shared, ip, port, promo_nicks, progress),
            update=update,
        )
        return
    launch_options = {"promo_batch": True} if promo_batch else {}
    shared["launch_task"] = asyncio.create_task(
        run_batch(shared, accounts, ip, port, mode, progress, tutorial, **launch_options)
    )
    if promo_batch:
        shared["promo_task"] = context.application.create_task(
            send_promo_report(update.effective_chat, shared, shared["launch_task"], promo_nicks, ip, port),
            update=update,
        )
        return
    texts, interval = message_options()
    if not tutorial and auto_messages_enabled() and texts:
        shared["message_bot"] = "auto"
        shared["message_task"] = asyncio.create_task(periodic_auto_messages(shared, texts, interval))


def slava_diagnostics(current):
    data = {k: current.get(k) for k in ("state", "in_world", "tutorial_task", "tutorial",
                                        "tutorial_stage", "route_progress",
                                        "story_action_status", "failure")}
    char = current.get("character") or {}
    data["character"] = {k: char.get(k) for k in ("position", "sync", "interior")}
    data["trace"] = (current.get("tutorial_trace") or [])[-5:]
    return data


async def run_slava_test(shared, chat, ip, port, nick):
    snapshots = []

    last_task = last_stage = None
    entered_world = False
    last_failure = None

    result = "timeout"
    entry = None
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def capture():
        nonlocal last_task, last_stage, entered_world, last_failure
        if entry is not None:
            current = slava_diagnostics(read_status(entry) or {})

            if current.get("in_world") is True:
                entered_world = True
                last_failure = None
            if current.get("failure"):
                last_failure = current["failure"]

            if current.get("tutorial_task"):
                last_task = current["tutorial_task"]
                last_stage = current.get("tutorial")

            if current and (not snapshots or snapshots[-1]["status"] != current):
                snapshots.append({"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                  "status": current})
                if len(snapshots) > 180:
                    del snapshots[20]
            return current
        return {}

    try:
        snapshot = resource_snapshot(shared)
        if snapshot is not None and snapshot[-1] == 0:
            result = "insufficient_memory"
        elif shared["stop_launch"]:
            result = "cancelled"
        else:
            shared["batch_attempted"] = 1
            process, status = await asyncio.to_thread(rakbot.launch, ip, port, nick, "auto", None, None, True, tutorial_test=True, auto_upgrade=False)
            entry = {"process": process, "status": status, "nick": nick,
                     "endpoint": f"{ip}:{port}", "proxy": False, "proxy_slot": None,
                     "mode": "auto", "tutorial_enabled": True}
            shared["bots"][1] = entry
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 1200
            last_progress_at = loop.time()
            previous_progress = None
            while True:
                details = capture()
                if shared["stop_launch"]:
                    result = "cancelled"
                    break
                stage = details.get("tutorial")
                if stage in ("failed", "completed"):
                    result = stage
                    break
                if process.poll() is not None:
                    result = "process_exited"
                    break
                character = details.get("character") or {}
                position = character.get("position")
                rounded = tuple(round(v, 1) for v in position) if isinstance(position, (list, tuple)) and len(position) == 3 and all(type(v) in (int, float) and math.isfinite(v) for v in position) else None
                progress = (details.get("state"), details.get("tutorial_task"), stage,
                            rounded, character.get("sync"), character.get("interior"),
                            details.get("route_progress"),
                            details.get("story_action_status"))
                now = loop.time()
                if progress != previous_progress:
                    previous_progress = progress
                    last_progress_at = now
                if now >= deadline:
                    break
                idle_limit = 75 if details.get("tutorial_task") else 120
                if now - last_progress_at >= idle_limit:
                    result = (stage or "waiting_quest") + "_timeout"
                    break
                await asyncio.sleep(1)
    except Exception as exc:
        result = "error:" + type(exc).__name__
    finally:
        if entry is not None:
            capture()
            try:
                await stop_process(entry)
            except Exception as exc:
                result += ":stop_error:" + type(exc).__name__
            capture()
        if result == "process_exited":
            if last_failure:
                result = last_failure["code"]
            elif snapshots and snapshots[-1]["status"].get("state") in LAUNCH_TERMINAL_STATES:
                result = snapshots[-1]["status"]["state"]
        report = {"test": "slava", "last_task": last_task, "last_stage": last_stage,
                  "entered_world": entered_world, "failure": last_failure,
                  "started": started, "result": result, "snapshots": snapshots}
        document = BytesIO(json.dumps(report, ensure_ascii=False, indent=2).encode())
        caption = (f"Тест Дяди Славы · {result}\nЗадание — {str(last_task or 'не получено')[:240]}"
                   f"\nЭтап — {last_stage or 'не получен'}")
        await chat.send_document(document=document, filename="slava_test.json", caption=caption)


async def begin_slava_test(update, context):
    if running(context):
        await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
        return
    endpoint = os.environ.get("BOT_TUTORIAL_TEST_ENDPOINT", "").strip()
    try:
        ip, port = parse_server_endpoint(endpoint)
        if port is None or endpoint != f"{ip}:{port}":
            raise ValueError("Invalid endpoint")
    except ValueError:
        await show_screen(update, "Для разрешённого теста задайте BOT_TUTORIAL_TEST_ENDPOINT в формате IP:порт "
                          "в переменных хостинга.", reply_markup=menu())
        return
    context.user_data.clear()
    shared = context.bot_data
    stop_messages(shared)
    bots(context).clear()
    shared.update(batch=secrets.token_hex(4), batch_total=1, batch_attempted=0, stop_launch=False)
    try:
        nick = rakbot.random_story_nick(ip, port, set())
    except ValueError as exc:
        await show_screen(update, str(exc), reply_markup=menu())
        return
    shared["launch_task"] = asyncio.create_task(run_slava_test(shared, update.effective_chat, ip, port, nick))
    await show_screen(update, f"Тест запущен: {ip}:{port}, один новый аккаунт, без прокси, автопрокачки и автосообщений. "
                      "После остановки пришлю последнее задание, этап и slava_test.json.", reply_markup=menu())


def format_cbt2_upgrade_log(cbt2_info: dict | None, *, max_trace: int | None = None) -> str:
    """Render a detailed step-by-step CBT2 auto-upgrade log with exact failure stage."""
    if not isinstance(cbt2_info, dict) or not cbt2_info.get("enabled"):
        return "Лог автопрокачки CBT2 недоступен (автопрокачка выключена или сервер не относится к CBT2)."
    lines = [
        f"Статус: {cbt2_info.get('summary') or cbt2_info.get('state') or 'неизвестно'}",
        f"Этап: {cbt2_info.get('stage_label') or cbt2_info.get('state') or '—'} ({cbt2_info.get('state') or '—'})",
    ]
    failed_stage = cbt2_info.get("failed_stage")
    failed_label = cbt2_info.get("failed_stage_label") or failed_stage
    failed_reason = cbt2_info.get("failed_reason")
    if failed_stage or failed_reason:
        lines.append(f"❌ На каком моменте упал: {failed_label or 'неизвестно'}" + (f" ({failed_stage})" if failed_stage and failed_stage != failed_label else ""))
        if failed_reason:
            lines.append(f"Причина сбоя: {failed_reason}")
        if cbt2_info.get("failed_at_utc"):
            lines.append(f"Время сбоя: {cbt2_info['failed_at_utc']}")
    vip_state = (
        "✅ активирован"
        if cbt2_info.get("vip_claimed")
        else "⏳ куплен, ожидание забора"
        if cbt2_info.get("vip_purchased")
        else f"⚠️ пропущен ({cbt2_info['vip_skipped_reason']})"
        if cbt2_info.get("vip_skipped_reason")
        else "⏳ не активирован"
    )
    lvl = cbt2_info.get("level") if cbt2_info.get("level") is not None else "?"
    target_lvl = cbt2_info.get("target_level") or 3
    lines.append(
        f"VIP Silver 365д: {vip_state}\n"
        f"Уровень: {lvl}/{target_lvl} • Кейсов открыто: {cbt2_info.get('cases_opened', 0)} • "
        f"Забрано EXP: {cbt2_info.get('exp_claimed_count', 0)} (+{cbt2_info.get('exp_claimed_points', 0)} EXP)"
    )
    if cbt2_info.get("last_sent"):
        lines.append(f"Последняя отправка: {cbt2_info['last_sent']}")
    if cbt2_info.get("last_received"):
        lines.append(f"Последний ответ UI: {cbt2_info['last_received']}")
    trace = cbt2_info.get("trace") or []
    if trace:
        shown = trace[-max_trace:] if (max_trace and len(trace) > max_trace) else trace
        header = (
            f"\n— пошаговый лог (последние {len(shown)} из {len(trace)}) —"
            if len(shown) < len(trace)
            else f"\n— пошаговый лог ({len(trace)} шагов) —"
        )
        lines.append(header)
        lines.extend(str(item) for item in shown)
    else:
        lines.append("\nПошаговый лог пока пуст.")
    return "\n".join(lines)


async def begin_cbt2_upgrade_test(update, context):
    if running(context):
        await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
        return
    context.user_data.clear()
    ip, port = CBT2_PARALLEL_AUTO_ENDPOINT
    await show_screen(
        update,
        "💎 Тест автопрокачки CBT2\n\n"
        "Создаёт 1 новый аккаунт, пропускает обучение Дяди Славы (/stopq), покупает и забирает "
        "VIP Silver 365д, открывает «Кейс Бомжа» и забирает EXP до 3 уровня.\n"
        "В реальном времени показывает каждый шаг и точный этап, если на каком-то моменте произойдёт сбой, "
        "а после завершения присылает полный отчёт cbt2_upgrade_test.json.",
        reply_markup=keyboard([
            [(f"▶ Запустить на ЗБТ2 ({ip}:{port})", "test:cbt2_upgrade:default")],
            [("🌐 Указать другой IP:порт", "test:cbt2_upgrade:custom")],
            [("↩ К тестам", "section:tests")],
        ]),
    )


async def begin_cbt2_transfer_test(update, context):
    if running(context):
        await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
        return
    context.user_data.clear()
    ip, port = cbt2_transfer.ZBT2_ENDPOINT
    await show_screen(
        update,
        "🏦 Автоперевод CBT2 / ЗБТ 2\n\n"
        "Запускается ровно один новый аккаунт и один поток только на "
        f"{ip}:{port}. Сначала существующая автопрокачка доводит персонажа до 3 уровня; "
        f"затем целевой маршрут — банкомат вокзала Нижегородск, счёт №1, ровно {cbt2_transfer.TRANSFER_AMOUNT:,} ₽.\n\n"
        "Перевод отправляется только после распознавания экранов банкомата и точного ввода суммы. "
        "Если экран обмена BC не подтверждает известный протокол, запуск остановится до списания BC. "
        "Никакой параллельной очереди или другого сервера не будет.",
        reply_markup=keyboard([
            [(f"▶ Запустить · {ip}:{port}", "test:cbt2_transfer:start")],
            [("↩ К тестам", "section:tests")],
        ]),
    )


async def start_cbt2_transfer_test(update, context):
    if running(context):
        await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
        return
    ip, port = cbt2_transfer.ZBT2_ENDPOINT
    context.user_data.clear()
    shared = context.bot_data
    stop_messages(shared)
    bots(context).clear()
    nick = rakbot.random_nick(ip, port, set())
    password = rakbot.generate_password()
    shared.update(batch=secrets.token_hex(4), batch_total=1, batch_attempted=1, stop_launch=False)
    await show_screen(
        update,
        f"🏦 Автоперевод запущен: {nick} @ {ip}:{port}\n"
        "Один игровой процесс. Статус уровня и банкомата появится в живом логе; в конце будет JSON-отчёт.",
        reply_markup=menu(),
    )
    progress = await update.effective_chat.send_message(
        f"🏦 CBT2 перевод · {nick} @ {ip}:{port}\n\nПодготовка единственного потока…"
    )
    shared["launch_task"] = asyncio.create_task(
        run_cbt2_upgrade_test(shared, update.effective_chat, ip, port, nick, password, progress,
                              money_transfer=True)
    )


async def start_cbt2_upgrade_test(update, context, ip: str, port: int):
    if running(context):
        await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
        return
    context.user_data.clear()
    brversion.VERSION_ENDPOINTS.add((str(ip).strip(), int(port)))
    shared = context.bot_data
    stop_messages(shared)
    bots(context).clear()
    nick = rakbot.random_nick(ip, port, set())
    password = rakbot.generate_password()
    shared.update(batch=secrets.token_hex(4), batch_total=1, batch_attempted=1, stop_launch=False)
    await show_screen(
        update,
        f"💎 Тест автопрокачки CBT2 запущен: {nick} @ {ip}:{port}\n"
        "Живой лог этапов идёт отдельным сообщением, в конце придёт полный JSON-отчёт.",
        reply_markup=menu(),
    )
    progress = await update.effective_chat.send_message(
        f"💎 Тест автопрокачки CBT2 — {nick} @ {ip}:{port}\n\nПодготовка запуска…"
    )
    shared["launch_task"] = asyncio.create_task(
        run_cbt2_upgrade_test(shared, update.effective_chat, ip, port, nick, password, progress)
    )


async def run_cbt2_upgrade_test(shared, chat, ip: str, port: int, nick: str, password: str, progress,
                               *, money_transfer: bool = False):
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    snapshots = []
    entry = None
    result = "timeout"
    fall_stage = None
    fall_reason = None
    prev_live_text = getattr(progress, "text", "")
    last_edit_at = 0.0

    def capture(details: dict):
        if not details:
            return
        cbt2_part = details.get("cbt2_setup") or {}
        transfer_part = details.get("cbt2_money_transfer") or {}
        compact = {
            "state": details.get("state"),
            "transfer_state": transfer_part.get("state"),
            "transfer_summary": transfer_part.get("summary"),
            "transfer_failed_reason": transfer_part.get("failed_reason"),
            "transfer_confirmed": transfer_part.get("transfer_confirmed"),
            "in_world": details.get("in_world"),
            "failure": details.get("failure"),
            "client_version_endpoint": details.get("client_version_endpoint"),
            "client_version": details.get("client_version"),
            "client_join_variant": details.get("client_join_variant"),
            "last_kick_reason": details.get("last_kick_reason"),
            "tutorial": details.get("tutorial"),
            "cbt2_state": cbt2_part.get("state"),
            "cbt2_stage": cbt2_part.get("stage_label"),
            "cbt2_summary": cbt2_part.get("summary"),
            "failed_stage": cbt2_part.get("failed_stage"),
            "failed_reason": cbt2_part.get("failed_reason"),
            "vip_claimed": cbt2_part.get("vip_claimed"),
            "level": cbt2_part.get("level"),
            "cases_opened": cbt2_part.get("cases_opened"),
        }
        if not snapshots or any(snapshots[-1].get(k) != v for k, v in compact.items()):
            snapshots.append({"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **compact})

    async def publish_live(header: str, details: dict, *, force: bool = False):
        nonlocal prev_live_text, last_edit_at
        now = time.monotonic()
        if not force and now - last_edit_at < 1.2:
            return
        cbt2_info = details.get("cbt2_setup")
        transfer_info = details.get("cbt2_money_transfer") or {}
        test_title = "🏦 CBT2 перевод" if money_transfer else "💎 Тест автопрокачки CBT2"
        transfer_lines = (
            "\n\nБанкомат: " + str(transfer_info.get("summary") or "ожидание уровня 3")
            + "\nСумма: " + str(transfer_info.get("transfer_amount") or cbt2_transfer.TRANSFER_AMOUNT)
            + " ₽ → счёт №1"
            if money_transfer else ""
        )
        version = details.get("client_version")
        join_variant = details.get("client_join_variant")
        version_line = (
            f"Сборка клиента CBT2: {version if version is not None else 'не применена'}"
            + (f" · профиль {join_variant}" if join_variant else "")
            + "\n"
        )
        body = (
            f"{test_title} — {nick} @ {ip}:{port}\n"
            f"{header}\n"
            f"Соединение: {details.get('state', 'connecting')}\n"
            + version_line + "\n"
            + format_cbt2_upgrade_log(cbt2_info, max_trace=12)
            + transfer_lines
        )[:3950]
        if body != prev_live_text:
            try:
                await progress.edit_text(body)
                prev_live_text = body
                last_edit_at = now
            except TelegramError:
                pass

    try:
        snapshot = resource_snapshot(shared)
        if snapshot is not None and snapshot[-1] == 0:
            result = "insufficient_ram"
            fall_stage = "launch"
            fall_reason = "недостаточно свободной RAM на хостинге"
        else:
            launch_kwargs = {"auto_upgrade": True}
            if money_transfer:
                launch_kwargs["cbt2_goal"] = "money_transfer"
            process, status_path = await asyncio.to_thread(
                rakbot.launch, ip, port, nick, "auto", password, None, False,
                **launch_kwargs,
            )
            entry = {
                "process": process,
                "status": status_path,
                "nick": nick,
                "endpoint": f"{ip}:{port}",
                "proxy": False,
                "proxy_label": "напрямую",
                "mode": "auto",
                "password": password,
                "tutorial_enabled": False,
            }
            shared["bots"][1] = entry
            loop = asyncio.get_running_loop()
            deadline = loop.time() + (900.0 if money_transfer else 300.0)
            while not shared.get("stop_launch"):
                details = read_status(entry)
                capture(details)
                cbt2_info = details.get("cbt2_setup") or {}
                transfer_info = details.get("cbt2_money_transfer") or {}
                cbt_state = cbt2_info.get("state")
                transfer_state = transfer_info.get("state")
                auth_state = details.get("state", "connecting")
                await publish_live("⏳ Выполнение теста…", details, force=False)
                if (money_transfer and transfer_state == "done") or (not money_transfer and cbt_state == "done"):
                    result = "done"
                    break
                if money_transfer and transfer_state == "partial":
                    fall_stage = transfer_state
                    fall_reason = transfer_info.get("failed_reason") or transfer_info.get("summary")
                    result = "partial:money_transfer"
                    break
                if cbt_state == "partial":
                    fall_stage = cbt2_info.get("failed_stage_label") or cbt2_info.get("failed_stage") or "partial"
                    fall_reason = cbt2_info.get("failed_reason") or cbt2_info.get("summary")
                    result = f"partial:{cbt2_info.get('failed_stage') or 'stopped'}"
                    break
                if process.poll() is not None or auth_state in LAUNCH_TERMINAL_STATES:
                    net_fail = details.get("failure") or {}
                    fall_stage = (
                        cbt2_info.get("failed_stage_label")
                        or (cbt2_info.get("stage_label") if cbt_state and cbt_state != "idle" else None)
                        or net_fail.get("stage")
                        or auth_state
                    )
                    fall_reason = (
                        cbt2_info.get("failed_reason")
                        or net_fail.get("reason")
                        or f"процесс завершился в состоянии {auth_state}"
                    )
                    result = f"dropped:{auth_state}"
                    break
                if loop.time() >= deadline:
                    fall_stage = (transfer_info.get("state") if money_transfer else None) or cbt2_info.get("stage_label") or cbt_state or auth_state
                    limit_sec = 900 if money_transfer else 300
                    fall_reason = f"превышен лимит времени теста ({limit_sec} сек.)"
                    result = f"timeout:{transfer_state if money_transfer else cbt_state or auth_state}"
                    break
                await asyncio.sleep(1.0)
            if shared.get("stop_launch") and result == "timeout":
                details_now = read_status(entry)
                cbt_now = details_now.get("cbt2_setup") or {}
                fall_stage = cbt_now.get("stage_label") or details_now.get("state")
                fall_reason = "остановлено пользователем"
                result = "stopped_by_user"
    except Exception as exc:
        result = "error:" + type(exc).__name__
        fall_stage = fall_stage or "exception"
        fall_reason = fall_reason or type(exc).__name__
    finally:
        final_details = read_status(entry) if entry is not None else {}
        if entry is not None:
            capture(final_details)
            try:
                await stop_process(entry)
            except Exception as exc:
                result += ":stop_error:" + type(exc).__name__
            final_details = read_status(entry) or final_details
            capture(final_details)
        cbt2_final = dict(final_details.get("cbt2_setup") or {})
        if not money_transfer and fall_stage and not cbt2_final.get("failed_stage_label"):
            cbt2_final["failed_stage_label"] = fall_stage
        if not money_transfer and fall_reason and not cbt2_final.get("failed_reason"):
            cbt2_final["failed_reason"] = fall_reason
        if cbt2_final:
            final_details = {**final_details, "cbt2_setup": cbt2_final}
        transfer_final = dict(final_details.get("cbt2_money_transfer") or {})
        if money_transfer and fall_reason and not transfer_final.get("failed_reason"):
            transfer_final["failed_reason"] = fall_reason
            transfer_final["summary"] = "⚠️ Перевод не подтверждён: " + fall_reason
        if transfer_final:
            final_details = {**final_details, "cbt2_money_transfer": transfer_final}

        verdict = (
            (f"✅ Перевод {cbt2_transfer.TRANSFER_AMOUNT:,} ₽ на счёт №1 подтверждён!".replace(",", " ")
             if money_transfer else "✅ Автопрокачка пройдена полностью!")
            if result == "done"
            else f"❌ Упал на этапе: {fall_stage or cbt2_final.get('failed_stage_label') or 'неизвестно'}"
                 + (f" — {fall_reason}" if fall_reason else "")
        )
        await publish_live(verdict, final_details, force=True)

        report = {
            "test": "cbt2_money_transfer" if money_transfer else "cbt2_auto_upgrade",
            "endpoint": f"{ip}:{port}",
            "nick": nick,
            "client_version_endpoint": final_details.get("client_version_endpoint"),
            "client_version": final_details.get("client_version"),
            "client_join_variant": final_details.get("client_join_variant"),
            "last_kick_reason": final_details.get("last_kick_reason"),
            "started_at": started,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "result": result,
            "failed_stage": cbt2_final.get("failed_stage") or fall_stage,
            "failed_stage_label": cbt2_final.get("failed_stage_label") or fall_stage,
            "failed_reason": cbt2_final.get("failed_reason") or fall_reason,
            "cbt2_setup": cbt2_final,
            "cbt2_money_transfer": transfer_final if money_transfer else None,
            "events": final_details.get("events", []),
            "engine_log": final_details.get("engine_log", []),
            "interface_events": final_details.get("interface_events", []),
            "snapshots": snapshots,
        }
        document = BytesIO(json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
        report_filename = "cbt2_money_transfer_test.json" if money_transfer else "cbt2_upgrade_test.json"
        caption_prefix = "Тест перевода ЗБТ 2" if money_transfer else "Тест автопрокачки CBT2"
        caption = f"{caption_prefix} ({nick}): {verdict}"[:1020]
        try:
            await chat.send_document(document=document, filename=report_filename, caption=caption)
        except TelegramError:
            logging.getLogger(__name__).warning("Failed to send %s", report_filename, exc_info=True)


CBT2_PARALLEL_AUTO_ENDPOINT = ("80.66.82.19", 7030)
CBT2_PARALLEL_AUTO_STREAMS = 5
CBT2_WAVE_COOLDOWN_SEC = 2.0
CBT2_WAVE_STAGGER_SEC = 0.025
CBT2_WAVE_MAX_BACKOFF_SEC = 10.0
CBT2_TRANSIENT_RETRY_LIMIT = 3
STORY_NICK_RETRY_LIMIT = 3
STORY_WAVE_SIZE = 5
LAUNCH_TERMINAL_STATES = (
    "timeout", "closed", "error", "registration_required", "nickname_taken",
    "connection_failed", "disconnected", "stopped", "handshake_timeout",
    "connection_rejected", "transport_error", "server_timeout", "auth_password_rejected",
    "client_update_required",
)
TRANSIENT_PRE_ENTRY_STATES = frozenset({
    "handshake_timeout",
    "connection_failed",
    "server_timeout",
    "transport_error",
    "timeout",
    "disconnected",
    "server_loading",
})

NEW_DODGE_ENDPOINT = ("80.66.82.19", 7030)
NEW_DODGE_STREAMS = 5
NEW_DODGE_LAUNCH_STAGGER_SEC = 0.08
NEW_DODGE_NEXT_ACCOUNT_DELAY_SEC = 0.35
NEW_DODGE_TRANSIENT_BACKOFF_SEC = 1.5
_DODGE_FILE_LOCK = threading.Lock()


def dodge_winners_path():
    return rakbot.DATA / "new_dodge_accounts.json"


def dodge_workers_root():
    return rakbot.DATA / "dodge_workers"


def load_dodge_winners() -> list[dict[str, str]]:
    path = dodge_winners_path()
    with _DODGE_FILE_LOCK:
        if not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    winners: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        nick = item.get("nick")
        password = item.get("password")
        if isinstance(nick, str) and nick.strip() and isinstance(password, str) and password:
            key = nick.strip().casefold()
            if key not in seen:
                seen.add(key)
                winners.append({"nick": nick.strip(), "password": password})
    return winners


def append_dodge_winner(nick: str, password: str) -> bool:
    clean_nick = str(nick or "").strip()
    clean_password = str(password or "")
    if not clean_nick or not clean_password:
        return False
    path = dodge_winners_path()
    with _DODGE_FILE_LOCK:
        existing_raw = []
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    existing_raw = loaded
            except (OSError, ValueError):
                existing_raw = []
        cleaned: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in existing_raw:
            if not isinstance(item, dict):
                continue
            n_val = item.get("nick")
            p_val = item.get("password")
            if isinstance(n_val, str) and n_val.strip() and isinstance(p_val, str) and p_val:
                k = n_val.strip().casefold()
                if k not in seen:
                    seen.add(k)
                    cleaned.append({"nick": n_val.strip(), "password": p_val})
        target_key = clean_nick.casefold()
        added = target_key not in seen
        if added:
            cleaned.append({"nick": clean_nick, "password": clean_password})
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(cleaned, f, ensure_ascii=False, indent=2)
        tmp.replace(path)
        return added


def is_dodge_running(shared) -> bool:
    runner = shared.get("dodge_runner")
    if not isinstance(runner, dict):
        return False
    task = runner.get("task")
    if task is not None and not task.done():
        return True
    active_entries = runner.get("active_entries") or {}
    return any(
        entry.get("process") is not None and entry["process"].poll() is None
        for entry in active_entries.values()
    )


def dodge_keyboard(shared):
    if is_dodge_running(shared):
        return keyboard([
            [("⏹ Стоп", "dodge:stop"), ("📥 Выслать json", "dodge:json")],
            [("↩ Назад", "section:accounts")],
        ])
    runner = shared.get("dodge_runner")
    has_history = bool(
        (isinstance(runner, dict) and (runner.get("registered_count", 0) > 0 or runner.get("cars_won", 0) > 0))
        or load_dodge_winners()
    )
    rows = [[("▶ Старт", "dodge:start")]]
    if has_history:
        rows.append([("📥 Выслать json", "dodge:json")])
    rows.append([("↩ Назад", "section:accounts")])
    return keyboard(rows)


def format_dodge_screen(shared) -> str:
    ip, port = NEW_DODGE_ENDPOINT
    running_now = is_dodge_running(shared)
    runner = shared.get("dodge_runner")
    winners = load_dodge_winners()
    if not running_now and not isinstance(runner, dict) and not winners:
        return (
            "🏎 New Dodge\n\n"
            f"🌐 Сервер: {ip}:{port} (CBT2, напрямую)\n"
            f"⚡ Потоков: {NEW_DODGE_STREAMS}\n"
            "🎁 Кейс: «КЕЙС: СЕРДЦЕ ПРАЗДНИКА» (на все BC: 1-е x10 = 8550 BC, 2-е x10 = 9000 BC + остаток по 900 BC)\n"
            "⚙️ Автопрокачка из настроек игнорируется, машина с /reward не забирается."
        )
    reg_count = int(runner.get("registered_count", 0)) if isinstance(runner, dict) else 0
    cars_won = max(
        int(runner.get("cars_won", 0)) if isinstance(runner, dict) else 0,
        len(winners),
    )
    state_title = "🟢 В работе" if running_now else "⏹ Остановлено"
    lines = [
        f"🏎 New Dodge — {state_title}",
        "",
        f"🌐 Сервер: {ip}:{port} ({NEW_DODGE_STREAMS} потоков)",
        "🎁 Кейс: «КЕЙС: СЕРДЦЕ ПРАЗДНИКА»",
        f"🏎 Выбито машин (Dodge SRT Tomahawk): {cars_won}",
        f"👤 Зарегистрировано аккаунтов: {reg_count}",
        f"✅ Завершено аккаунтов: {int(runner.get('completed_accounts', 0)) if isinstance(runner, dict) else 0}"
        f" • ⚠️ Ошибок: {int(runner.get('failed_accounts', 0)) if isinstance(runner, dict) else 0}",
        f"🎲 Прокручено призов: {int(runner.get('finished_prizes_rolled', 0)) if isinstance(runner, dict) else 0}",
    ]
    if isinstance(runner, dict) and runner.get("last_reward_samples"):
        samples = ", ".join(str(name) for name in runner["last_reward_samples"][:6])
        lines.append(f"🎁 Последние награды /reward: {samples}")
    if isinstance(runner, dict) and runner.get("last_fail_reason") and not running_now:
        lines.append(f"⚠️ Последняя ошибка: {runner['last_fail_reason']}")
    if running_now and isinstance(runner, dict):
        active_map = runner.get("active_entries") or {}
        alive_slots = [
            (slot, item)
            for slot, item in sorted(active_map.items())
            if item.get("process") is not None and item["process"].poll() is None
        ]
        lines.append(f"⚡ Активных потоков: {len(alive_slots)}/{NEW_DODGE_STREAMS}")
        for slot, item in alive_slots:
            st_info = read_state_info(item)
            cbt_st = st_info.get("cbt2_state") or st_info.get("state") or "connecting"
            opened = int(st_info.get("cbt2_cases_opened") or 0)
            rolled = int(st_info.get("cbt2_prizes_rolled") or 0)
            opened_part = f" (кейсов: {opened}, призов: {rolled})" if opened or rolled else ""
            lines.append(f"  • #{slot} {item['nick']} — {cbt_st}{opened_part}")
    elif isinstance(runner, dict) and runner.get("stop_reason"):
        lines.append(f"\n⚠️ {runner['stop_reason']}")
    return "\n".join(lines)


async def show_dodge_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    shared = context.bot_data
    text = format_dodge_screen(shared)
    markup = dodge_keyboard(shared)
    msg = await show_screen(update, text, reply_markup=markup)
    if msg is None and update.callback_query is not None:
        msg = update.callback_query.message
    runner = shared.get("dodge_runner")
    if isinstance(runner, dict) and is_dodge_running(shared) and msg is not None:
        runner["status_message"] = msg
        runner["last_published_text"] = text


async def send_dodge_winners_json(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return
    winners = [
        {"nick": item["nick"], "password": item["password"]}
        for item in load_dodge_winners()
    ]
    payload = json.dumps(winners, ensure_ascii=False, indent=2).encode("utf-8")
    doc = BytesIO(payload)
    caption = f"🏎 Dodge SRT Tomahawk — аккаунтов: {len(winners)}"
    try:
        await chat.send_document(
            document=doc,
            filename="new_dodge_accounts.json",
            caption=caption,
        )
    except TelegramError:
        logging.getLogger(__name__).warning("Failed to send new_dodge_accounts.json", exc_info=True)


async def stop_dodge_runner(shared) -> None:
    runner = shared.get("dodge_runner")
    if not isinstance(runner, dict):
        return
    runner["stop"] = True
    task = runner.get("task")
    if task is not None and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=8.0)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        except (asyncio.CancelledError, Exception):
            pass
    active_entries = list((runner.get("active_entries") or {}).values())
    runner["active_entries"] = {}
    if active_entries:
        await stop_all_processes(active_entries)
    shutil.rmtree(dodge_workers_root(), ignore_errors=True)
    runner["running"] = False


async def run_dodge_farmer(shared, runner: dict) -> None:
    ip, port = NEW_DODGE_ENDPOINT
    worker_root = dodge_workers_root()
    worker_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    nick_lock = asyncio.Lock()
    launch_lock = asyncio.Lock()
    publish_lock = asyncio.Lock()
    last_publish_at = 0.0
    backoff_until = 0.0
    last_launch_mono = 0.0

    async def publish_status(*, force: bool = False) -> None:
        nonlocal last_publish_at, backoff_until
        msg = runner.get("status_message")
        if msg is None:
            return
        now = time.monotonic()
        if now < backoff_until:
            return
        if not force and (publish_lock.locked() or now - last_publish_at < 2.0):
            return
        async with publish_lock:
            msg = runner.get("status_message")
            if msg is None:
                return
            now = time.monotonic()
            if now < backoff_until or (not force and now - last_publish_at < 2.0):
                return
            text = format_dodge_screen(shared)
            if text == runner.get("last_published_text") and not force:
                return
            last_publish_at = now
            try:
                await msg.edit_text(text, reply_markup=dodge_keyboard(shared))
                runner["last_published_text"] = text
            except RetryAfter as exc:
                retry_sec = float(getattr(exc, "retry_after", 3.0) or 3.0)
                backoff_until = time.monotonic() + min(30.0, max(1.0, retry_sec))
            except BadRequest as exc:
                if "message is not modified" in str(exc).casefold():
                    runner["last_published_text"] = text
                else:
                    runner["status_message"] = None
            except TelegramError:
                pass

    async def _stream_loop(slot_no: int) -> None:
        nonlocal last_launch_mono
        if slot_no > 1 and NEW_DODGE_LAUNCH_STAGGER_SEC > 0:
            await asyncio.sleep((slot_no - 1) * NEW_DODGE_LAUNCH_STAGGER_SEC)
        while not runner["stop"]:
            snap = resource_snapshot(shared)
            if snap is not None and snap[-1] == 0 and not runner["active_entries"]:
                runner["stop_reason"] = "Остановлено: недостаточно свободной RAM с учётом резерва."
                runner["stop"] = True
                break
            async with nick_lock:
                nick = rakbot.random_nick(ip, port, runner["used_nicks"])
                runner["used_nicks"].add(nick.casefold())
            password = rakbot.generate_password()
            entry = None
            status_path = None
            transient_drop = False
            recorded_dodge_for_bot = 0
            account_registered = False

            def _sync_dodge_hits(curr_entry) -> bool:
                nonlocal recorded_dodge_for_bot
                st_snap = read_state_info(curr_entry)
                hits = int(st_snap.get("cbt2_dodge_count") or 0)
                if not st_snap.get("cbt2_reward_verified"):
                    return False
                cbt2_full = read_status(curr_entry).get("cbt2_setup") or {}
                if not cbt2_full.get("reward_verified"):
                    return False
                hits = max(hits, int(cbt2_full.get("dodge_count") or 0))
                if hits > recorded_dodge_for_bot:
                    runner["cars_won"] += (hits - recorded_dodge_for_bot)
                    recorded_dodge_for_bot = hits
                    append_dodge_winner(nick, password)
                    return True
                return False

            try:
                async with launch_lock:
                    if runner["stop"]:
                        break
                    now_m = time.monotonic()
                    due_at = max(now_m, last_launch_mono + NEW_DODGE_LAUNCH_STAGGER_SEC)
                    last_launch_mono = due_at
                wait_gap = due_at - time.monotonic()
                if wait_gap > 0:
                    await asyncio.sleep(wait_gap)
                if runner["stop"]:
                    break
                try:
                    process, status_path = await asyncio.to_thread(
                        rakbot.launch,
                        ip,
                        port,
                        nick,
                        "auto",
                        password,
                        None,
                        False,
                        auto_upgrade=False,
                        cbt2_goal="holiday_dodge",
                        profile_root=worker_root,
                    )
                except Exception as exc:
                    logging.getLogger(__name__).error("New Dodge launch failed: %s", type(exc).__name__)
                    transient_drop = True
                    process = None

                if process is None:
                    await asyncio.sleep(NEW_DODGE_TRANSIENT_BACKOFF_SEC)
                    continue

                entry = {
                    "process": process,
                    "status": status_path,
                    "nick": nick,
                    "endpoint": f"{ip}:{port}",
                    "proxy": False,
                    "proxy_slot": None,
                    "proxy_label": "напрямую",
                    "mode": "auto",
                    "password": password,
                    "tutorial_enabled": False,
                }
                runner["active_entries"][slot_no] = entry
                await publish_status(force=False)

                loop = asyncio.get_running_loop()
                started_mono = loop.time()
                auth_deadline = started_mono + 45.0
                full_deadline = started_mono + 150.0

                while not runner["stop"] and process.poll() is None:
                    st_info = read_state_info(entry)
                    state = st_info.get("state", "connecting")
                    if not account_registered and (
                        state in ("authenticated", "submitted") or world_evidence(st_info)
                    ):
                        account_registered = True
                        runner["registered_count"] += 1
                        await publish_status(force=True)

                    if _sync_dodge_hits(entry):
                        await publish_status(force=True)

                    cbt2_state = st_info.get("cbt2_state")
                    if cbt2_state in ("done", "partial"):
                        break
                    if state in LAUNCH_TERMINAL_STATES:
                        if not account_registered and state in TRANSIENT_PRE_ENTRY_STATES:
                            transient_drop = True
                        break
                    now_loop = loop.time()
                    if not account_registered and now_loop >= auth_deadline:
                        transient_drop = True
                        break
                    if now_loop >= full_deadline:
                        break
                    await publish_status(force=False)
                    await asyncio.sleep(0.2)
            finally:
                final_state = {}
                final_cbt2 = {}
                if entry is not None:
                    final_state = read_state_info(entry)
                    final_cbt2 = read_status(entry).get("cbt2_setup") or {}
                    if not account_registered:
                        if final_state.get("state") in ("authenticated", "submitted") or world_evidence(final_state):
                            account_registered = True
                            runner["registered_count"] += 1
                    _sync_dodge_hits(entry)
                    rolled = int(final_state.get("cbt2_prizes_rolled") or final_cbt2.get("total_prizes_rolled") or 0)
                    if final_state.get("cbt2_state") == "done" or final_cbt2.get("state") == "done":
                        runner["completed_accounts"] += 1
                        runner["finished_prizes_rolled"] += rolled
                        runner["last_reward_samples"] = list(
                            final_state.get("cbt2_reward_sample_names") or final_cbt2.get("reward_sample_names") or []
                        )
                    elif not runner.get("stop"):
                        runner["failed_accounts"] += 1
                        terminal_state = final_state.get("state")
                        cbt2_summary = str(final_cbt2.get("summary") or "").strip()
                        runner["last_fail_reason"] = (
                            final_cbt2.get("failed_reason")
                            or (terminal_state if terminal_state in LAUNCH_TERMINAL_STATES else None)
                            or cbt2_summary
                            or final_state.get("cbt2_state")
                            or terminal_state
                            or "worker завершился без подтверждения результата"
                        )
                    runner["active_entries"].pop(slot_no, None)
                    try:
                        await stop_process(entry)
                    except Exception:
                        pass
                elif not runner.get("stop"):
                    runner["failed_accounts"] += 1
                    runner["last_fail_reason"] = "не удалось запустить CBT2 worker"
                if status_path is not None:
                    shutil.rmtree(status_path.parent, ignore_errors=True)

            if runner["stop"]:
                break
            delay_sec = NEW_DODGE_TRANSIENT_BACKOFF_SEC if transient_drop else NEW_DODGE_NEXT_ACCOUNT_DELAY_SEC
            if delay_sec > 0:
                await asyncio.sleep(delay_sec)

    try:
        await asyncio.gather(*(_stream_loop(slot) for slot in range(1, NEW_DODGE_STREAMS + 1)))
    finally:
        active_left = list((runner.get("active_entries") or {}).values())
        runner["active_entries"] = {}
        if active_left:
            await stop_all_processes(active_left)
        shutil.rmtree(worker_root, ignore_errors=True)
        runner["running"] = False
        await publish_status(force=True)


async def start_dodge_runner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    shared = context.bot_data
    if is_dodge_running(shared):
        await show_dodge_menu(update, context)
        return
    snapshot = resource_snapshot(shared)
    if snapshot is not None and snapshot[-1] == 0:
        await show_screen(
            update,
            "Недостаточно свободной RAM для запуска New Dodge.\n\n" + resource_summary(shared),
            reply_markup=dodge_keyboard(shared),
        )
        return
    winners = load_dodge_winners()
    used_nicks = {item["nick"].casefold() for item in winners}
    runner = {
        "running": True,
        "stop": False,
        "stop_reason": None,
        "task": None,
        "active_entries": {},
        "used_nicks": used_nicks,
        "registered_count": 0,
        "completed_accounts": 0,
        "failed_accounts": 0,
        "last_fail_reason": None,
        "finished_prizes_rolled": 0,
        "last_reward_samples": [],
        "cars_won": len(winners),
        "status_message": None,
        "last_published_text": None,
    }
    shared["dodge_runner"] = runner
    runner["task"] = asyncio.create_task(run_dodge_farmer(shared, runner))
    await show_dodge_menu(update, context)


def batch_launch_concurrency(ip, port, mode, *, batched=False):
    """Return 5 simultaneous connection streams strictly for CBT2 80.66.82.19:7030 in 'auto' mode; 1 otherwise.

    A promo batch («Промо-М67» / «♾ Безлимит») is always sequential: five accounts join one
    by one with the join gap, so no other bot is connecting while the batch is still open.
    """
    if batched:
        return 1
    try:
        endpoint = (str(ip).strip(), int(port))
    except (TypeError, ValueError):
        return 1
    if mode == "auto" and endpoint == CBT2_PARALLEL_AUTO_ENDPOINT:
        return CBT2_PARALLEL_AUTO_STREAMS
    return 1


def _story_account_document(entry, ip, port):
    """Build the same small, credential-only profile as the legacy receipt.

    ``device_seed`` and unrelated local diagnostics are deliberately not
    exported.  The endpoint is checked when the profile contains it; the
    launch arguments are a safe fallback for in-process handles that only
    keep a nick/password snapshot.
    """
    account = read_bot_account(entry)
    nick = entry.get("nick")
    password = account.get("password")
    if account.get("nick") != nick or not isinstance(password, str) or not password:
        return None
    if account.get("ip") not in (None, ip) or account.get("port") not in (None, port):
        return None
    return {
        "ip": ip,
        "ip_port": f"{ip}:{port}",
        "port": port,
        "nick": nick,
        "password": password,
        "story_completed": bool(story_account_completed(entry)),
    }


def _record_story_account_result(entry, ip, port):
    """Build the export document and mirror the result into the local profile.

    The Telegram ``account.json`` is built from the returned document.  When a
    real on-disk profile exists (the normal subprocess/in-process launch), its
    ``account.json`` is also updated with the same fields — preserving local
    fields such as ``device_seed`` — so the hosting copy records whether the
    story was passed (``story_completed``) even when delivery to Telegram is
    not possible.  Snapshot-only entries without a profile file are simply
    returned unchanged.
    """
    account = _story_account_document(entry, ip, port)
    if account is None:
        return None
    status = entry.get("status")
    if not hasattr(status, "with_name"):
        return account
    try:
        path = status.with_name("account.json")
        if not path.is_file():
            return account
        current = json.loads(path.read_text())
        if not isinstance(current, dict):
            current = {}
        updated = dict(current)
        updated.update(account)
        tmp = path.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
            json.dump(updated, handle, ensure_ascii=False, indent=2)
        tmp.replace(path)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logging.getLogger(__name__).warning("Story account profile record failed: %s", type(exc).__name__)
    return account


async def send_story_account_report(progress, entry, ip, port):
    """Send one completed account's profile, never a batch reward report."""
    if entry.get("account_delivery") == "failed":
        # The request may already have reached Telegram; never blindly retry it.
        return False
    if getattr(getattr(progress, "chat", None), "type", None) != "private":
        entry["account_delivery"] = "invalid"
        return False
    if entry.get("account_delivery") == "sent":
        return True
    account = _record_story_account_result(entry, ip, port)
    if account is None:
        entry["account_delivery"] = "invalid"
        logging.getLogger(__name__).warning("Story account profile is missing or does not match the launch")
        return False
    payload = json.dumps(account, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        await progress.reply_document(
            document=BytesIO(payload), filename="account.json",
            caption=(f"Дядя Слава · {entry['nick']} · {ip}:{port}\n"
                     "Файл account.json содержит пароль. Храните его в тайне."),
            protect_content=True,
        )
    except Exception as exc:
        # A failed request may already have reached Telegram.  Do not retry
        # blindly or log the profile/password.
        entry["account_delivery"] = "failed"
        logging.getLogger(__name__).warning("Story account delivery failed: %s", type(exc).__name__)
        return False
    entry["account_delivery"] = "sent"
    return True


def story_account_delivery_ready(entry):
    """Do not publish credentials from the batch fallback before a clean exit.

    Snapshot-only callers without a process handle retain the old test/API
    behaviour.  Real worker handles expose ``poll``; a live or failed process
    must not be treated as a completed server session.
    """
    poll = getattr(entry.get("process"), "poll", None)
    if not callable(poll):
        return True
    try:
        return poll() == 0
    except Exception:
        return False


async def send_story_batch_report(progress, entries, ip, port):
    """Compatibility wrapper: deliver individual files, never slava_completed.json."""
    seen = set()
    for entry in entries.values():
        nick = str(entry.get("nick") or "")
        key = nick.casefold()
        if key in seen or entry.get("account_delivery") in {"sent", "failed"}:
            continue
        if story_account_completed(entry) and story_account_delivery_ready(entry):
            seen.add(key)
            await send_story_account_report(progress, entry, ip, port)


def story_account_completed(entry):
    """Return true only for the worker's terminal story signal.

    For new accounts the worker publishes ``story_chain`` only after the full
    post-story chain (bank/skin/shop/reward/case/vehicle) is acknowledged.
    For SLAVA REG existing accounts the worker instead terminates right after
    the verified 20 000₽ Uncle Slav reward and publishes the same terminal
    ``story_chain`` signal; generic ``authenticated``/``in_world`` states, a
    ``story_progress`` snapshot or an ordinary exit are never sufficient.
    """
    if entry.get("story_completed"):
        return True
    details = read_status(entry) or {}
    chain = details.get("story_chain")
    completed = (
        details.get("story_chain_completed") is True
        or (isinstance(chain, dict) and chain.get("completed") is True)
    )
    if completed:
        entry["story_completed"] = True
    return bool(completed)


async def run_batch(shared, accounts, ip, port, mode, progress, tutorial=False, *, promo_batch=False, unlimited=False,
                    sequential_finish=False):
    # Tutorial runs use parallel waves by default.  ``sequential_finish`` is
    # kept as an explicit compatibility mode for callers that need one-at-a-
    # time processing; it is no longer forced merely because tutorial=True.
    story_waves = bool(tutorial) and not sequential_finish
    sequential_finish = bool(sequential_finish)
    shared["story_wave_mode"] = story_waves
    launch_options = {"auto_upgrade": False, "skip_prologue": False} if promo_batch else {}
    story_limit = slava_limit()
    if tutorial and (not accounts or not count_within_limit(len(accounts), story_limit)):
        raise ValueError("Invalid tutorial batch size")
    entries = shared["bots"]
    used_story_nicks = {nick.casefold() for nick, _ in accounts} if tutorial or promo_batch else set()
    promo_origins = {}
    previous = progress.text
    concurrency = (STORY_WAVE_SIZE if story_waves else
                   1 if sequential_finish else
                   batch_launch_concurrency(ip, port, mode, batched=promo_batch))
    last_publish_at = 0.0
    publish_backoff_until = 0.0
    publish_busy = False

    def replacement_registration_nick(entry, attempt, end_state):
        limit = PROMO_NICK_RETRY_LIMIT if promo_batch else STORY_NICK_RETRY_LIMIT
        if (not (tutorial or promo_batch) or shared["stop_launch"] or entry.get("entered") or entry.get("stop_requested")
                or entry["mode"] != "auto" or (not promo_batch and entry.get("password") is not None)
                or attempt >= limit or end_state != "nickname_taken"):
            return None
        try:
            if promo_batch:
                # The server said this nickname is taken: regenerate a completely
                # new RP nick (new first name and surname, e.g.
                # Leonid_Perevragin / Sasha_Regehenov), skipping everyone who is
                # online right now.  Keeping the old first name only produced
                # Ivan_Petrov -> Ivan_Ivanov style repeats.
                busy = online_nicks(ip, port, refresh=True) | {entry["nick"].casefold()}
                nick = rakbot.random_rp_nick(ip, port, used_story_nicks, busy=busy)
            else:
                nick = rakbot.random_story_nick(ip, port, used_story_nicks)
        except ValueError:
            return None
        used_story_nicks.add(nick.casefold())
        if promo_batch:
            promo_origins[nick] = entry["promo_original_nick"]
        return nick

    async def publish(header="Поочерёдный запуск", *, force=True):
        nonlocal previous, last_publish_at, publish_backoff_until, publish_busy
        now = time.monotonic()
        if now < publish_backoff_until:
            return
        if not force and (publish_busy or now - last_publish_at < 2.2):
            return
        text = "📡 Статус подключений\n\n" + header + "\n\n" + batch_summary(shared)
        if text != previous:
            publish_busy = True
            last_publish_at = now
            try:
                await progress.edit_text(text)
                previous = text
            except RetryAfter as exc:
                retry_sec = float(getattr(exc, "retry_after", 3.0) or 3.0)
                publish_backoff_until = time.monotonic() + min(30.0, max(1.0, retry_sec))
            except TelegramError:
                pass
            finally:
                publish_busy = False

    async def wait_for_story_completion(entry, number, nick, *, wave_no=None):
        """Wait for full-chain confirmation and a clean exit before release."""
        next_wave = wave_no is not None
        stop_message = ("Следующая волна не запущена." if next_wave
                        else "Следующий аккаунт не запущен.")
        progress_message = (f"Партия #{wave_no} ждёт всех аккаунтов." if next_wave
                            else "Следующий зайдёт после подтверждения прохождения.")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SLAVA_REG_ACCOUNT_TIMEOUT_SEC
        while not shared["stop_launch"]:
            # Poll first, then read status: a fast worker can publish its final
            # status in the same transition that makes poll() return an exit code.
            returncode = entry["process"].poll()
            if story_account_completed(entry):
                if returncode is None:
                    # The worker has confirmed the chain but is still closing
                    # its socket.  Never kill it here: the next account must
                    # wait for the real process exit and the final status.
                    await publish(f"Аккаунт {number} — {nick} завершает сюжет; ждём выход клиента.",
                                  force=False)
                    await asyncio.sleep(SLAVA_REG_POLL_SEC)
                    continue
                if returncode != 0:
                    _record_story_account_result(entry, ip, port)
                    await publish(f"Очередь остановлена: клиент {number} — {nick} завершился с ошибкой "
                                  f"({returncode}) после подтверждения цепочки. {stop_message}", force=True)
                    return False
                entry["stop_requested"] = True
                delivered = await send_story_account_report(progress, entry, ip, port)
                if not delivered and entry.get("account_delivery") != "sent":
                    await publish(f"Аккаунт {number} — {nick}: account.json не отправлен; "
                                  "файл профиля сохранён на хостинге.", force=True)
                return True
            details = read_status(entry) or {}
            if returncode is not None:
                _record_story_account_result(entry, ip, port)
                await publish(f"Очередь остановлена: аккаунт {number} — {nick} завершил работу без подтверждения "
                              f"прохождения сюжета. {stop_message}", force=True)
                return False
            if details.get("tutorial") == "failed":
                entry["stop_requested"] = True
                try:
                    await stop_process(entry)
                except Exception as exc:
                    logging.getLogger(__name__).warning("Failed to stop failed story client: %s", type(exc).__name__)
                _record_story_account_result(entry, ip, port)
                await publish(f"Очередь остановлена: аккаунт {number} — {nick} не подтвердил прохождение сюжета. "
                              f"{stop_message}", force=True)
                return False
            if loop.time() >= deadline:
                entry["stop_requested"] = True
                entry["quest_timeout"] = True
                try:
                    await stop_process(entry)
                except Exception as exc:
                    logging.getLogger(__name__).warning("Failed to stop timed-out story client: %s", type(exc).__name__)
                _record_story_account_result(entry, ip, port)
                await publish(f"Очередь остановлена: аккаунт {number} — {nick} не прошёл сюжет за отведённое время. "
                              f"{stop_message}", force=True)
                return False
            await publish(f"Аккаунт {number} — {nick} проходит сюжет. {progress_message}", force=False)
            await asyncio.sleep(SLAVA_REG_POLL_SEC)
        return False

    async def _run_story_waves(pending):
        """Run tutorial accounts in parallel waves with an all-or-nothing barrier."""
        nonlocal number
        launch_lock = asyncio.Lock()
        wave_no = 0

        class WaveFailed(Exception):
            pass

        async def stop_entries(items):
            async def stop_one(entry):
                if entry is None:
                    return
                try:
                    if entry["process"].poll() is not None:
                        return
                except Exception:
                    pass
                entry["stop_requested"] = True
                try:
                    await stop_process(entry)
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "Failed to stop story wave client: %s", type(exc).__name__)

            await asyncio.gather(*(stop_one(entry) for entry in items if entry is not None))

        async def select_proxy():
            """Select and validate a slot without racing other wave members."""
            if brversion.is_direct_only_endpoint(ip, port):
                return {"index": 0, "address": None, "used": 0, "label": "напрямую"}
            tried = set()
            while not shared["stop_launch"]:
                slot = pick_proxy(shared, exclude=tried)
                if slot is not None:
                    if slot["address"] is None:
                        return slot
                    results = None
                    for attempt in (1, 2):
                        await publish(f"Проверка SOCKS5 перед ботом #{slot['label']}"
                                      + (" (повтор)" if attempt == 2 else ""))
                        results = await asyncio.to_thread(configured_test, slot["address"])
                        if len(results) == 4 and all(line.startswith("✅") for line in results):
                            break
                    if len(results) == 4 and all(line.startswith("✅") for line in results):
                        return slot
                    tried.add(slot["address"])
                    await publish(f"Прокси {slot['label']} не прошёл UDP-проверку — пробую следующий")
                    continue
                if proxy_enabled() and shared.get("auto_proxy_refreshes", 0) < 2:
                    shared["auto_proxy_refreshes"] = shared.get("auto_proxy_refreshes", 0) + 1
                    await publish("🔄 Пул прокси исчерпался — автоматически ищу рабочий SOCKS5…")
                    try:
                        await refresh_free_proxies(shared, progress, 25)
                    except Exception as exc:
                        logging.getLogger(__name__).warning(
                            "Story proxy refresh failed: %s", type(exc).__name__)
                    tried.clear()
                    continue
                return None
            return None

        async def launch_member(head, slot, wave_number, stagger_idx=0, nick_retry=0):
            """Launch one member, retrying only its own nickname conflict."""
            nonlocal number
            nick, password = head[0], head[1]
            use_existing = bool(len(head) > 2 and head[2])
            launch_mode = "existing" if use_existing else mode
            entry = None
            try:
                if stagger_idx and CBT2_WAVE_STAGGER_SEC > 0:
                    await asyncio.sleep(stagger_idx * CBT2_WAVE_STAGGER_SEC)
                for attempt in range(nick_retry, STORY_NICK_RETRY_LIMIT + 1):
                    if shared["stop_launch"]:
                        return entry
                    # Process creation and slot selection are serialized; the
                    # game session itself runs concurrently after this block.
                    async with launch_lock:
                        if shared["stop_launch"]:
                            return entry
                        snapshot = resource_snapshot(shared)
                        if snapshot is not None and snapshot[-1] == 0:
                            await publish("Очередь остановлена: недостаточно свободной RAM с учётом резерва",
                                          force=True)
                            return None
                        proxy_slot = await select_proxy()
                        if proxy_slot is None:
                            await publish("Очередь остановлена: нет свободного IP-слота для текущей волны. "
                                          "Следующая волна не запущена.", force=True)
                            return None
                        proxy = proxy_slot["address"]
                        try:
                            process, status = await asyncio.to_thread(
                                rakbot.launch, ip, port, nick, launch_mode, password, proxy,
                                tutorial, **launch_options)
                        except Exception as exc:
                            logging.getLogger(__name__).error("RakBot launch failed: %s", type(exc).__name__)
                            await publish(f"Очередь остановлена: не удалось запустить аккаунт {slot} — {nick}. "
                                          "Следующая волна не запущена.", force=True)
                            return None
                        entry = {
                            "process": process, "status": status, "nick": nick,
                            "endpoint": f"{ip}:{port}", "proxy": bool(proxy),
                            "proxy_slot": proxy, "proxy_label": proxy_slot.get("label", "напрямую"),
                            "mode": launch_mode, "password": password, "tutorial_enabled": tutorial,
                            "launch_pending": True, "requeued": False,
                        }
                        entries[slot] = entry
                        number = max(number, slot)
                        shared["batch_attempted"] = max(shared.get("batch_attempted", 0), slot)

                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + 60
                    terminal_state = None
                    while not shared["stop_launch"] and process.poll() is None:
                        state = read_state(entry)
                        if state in ("authenticated", "submitted"):
                            entry["entered"] = True
                            entry["account_ready"] = True
                            break
                        if state in LAUNCH_TERMINAL_STATES:
                            terminal_state = state
                            await stop_process(entry)
                            break
                        if loop.time() >= deadline:
                            entry["launch_timeout"] = True
                            await stop_process(entry)
                            break
                        await asyncio.sleep(0.25)
                    entry.pop("launch_pending", None)
                    if shared["stop_launch"]:
                        return entry
                    confirmed = story_account_completed(entry)
                    if not entry.get("entered") and not confirmed:
                        end_state = terminal_state or read_state(entry)
                        replacement = replacement_registration_nick(entry, attempt, end_state)
                        if replacement is not None:
                            entry["stop_requested"] = True
                            await stop_process(entry)
                            await publish(f"Ник {nick} занят на сервере. Бот #{slot} пробует RP-ник {replacement}.")
                            nick = replacement
                            continue
                        await publish(f"Очередь остановлена: аккаунт {slot} — {nick} не вошёл в игру. "
                                      "Следующая волна не запущена.", force=True)
                        return None
                    return entry
                return None
            except Exception as exc:
                logging.getLogger(__name__).error("Story wave member failed: %s", type(exc).__name__)
                await publish(f"Ошибка запуска волны: {type(exc).__name__}", force=True)
                return None
            finally:
                if entry is not None:
                    entry.pop("launch_pending", None)

        # SLAVA REG (existing accounts) does not use the all-or-nothing wave
        # barrier below.  Up to STORY_WAVE_SIZE bots are in game at once; the
        # worker exits right after the verified 20 000 reward, and as soon as
        # that process has exited cleanly (and its account.json was sent) the
        # next account in list order takes the freed slot.  Any failure still
        # stops the whole queue and stops the remaining live members.
        rolling_slava_reg = bool(tutorial and mode == "existing" and not promo_batch)
        if rolling_slava_reg:

            async def stop_tracked(slots, tasks):
                # Gather first (rather than cancelling) so a member that is
                # still inside rakbot.launch can finish creating its entry;
                # setting stop_launch makes launch/wait loops unwind, then
                # every live client in this run is stopped explicitly.
                shared["stop_launch"] = True
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                for slot in slots:
                    entry = entries.get(slot)
                    if isinstance(entry, dict):
                        _record_story_account_result(entry, ip, port)
                await stop_entries([entries.get(slot) for slot in slots])

            tracked_slots = []
            launch_tasks = {}
            wait_tasks = {}
            try:
                # Initial window: launch up to STORY_WAVE_SIZE members first,
                # exactly like a wave launch, before waiting on any of them.
                while pending and len(tracked_slots) < STORY_WAVE_SIZE and not shared["stop_launch"]:
                    head = pending.pop(0)
                    slot = number + 1
                    number += 1
                    tracked_slots.append(slot)
                    task = asyncio.create_task(
                        launch_member(head, slot, 0, len(tracked_slots) - 1))
                    launch_tasks[task] = slot
                shared["batch_pending_count"] = len(pending)
                shared["batch_connecting_count"] = len(launch_tasks)
                shared["batch_queue_settled"] = False
                results = await asyncio.gather(*launch_tasks, return_exceptions=True) if launch_tasks else []
                launch_tasks.clear()
                if shared["stop_launch"] or any(not isinstance(result, dict) for result in results):
                    for result in results:
                        if isinstance(result, Exception):
                            logging.getLogger(__name__).error(
                                "SLAVA REG launch failed: %s", type(result).__name__)
                    await stop_tracked(tracked_slots, [])
                    if not shared["stop_launch"]:
                        await publish("Очередь остановлена: не все аккаунты окна запущены. "
                                      "Следующий аккаунт не запущен.", force=True)
                    return False

                for slot in tracked_slots:
                    entry = entries.get(slot)
                    if not isinstance(entry, dict):
                        await stop_tracked(tracked_slots, list(wait_tasks))
                        return False
                    task = asyncio.create_task(
                        wait_for_story_completion(entry, slot, entry["nick"], wave_no=None))
                    wait_tasks[task] = slot
                shared["batch_connecting_count"] = 0

                while wait_tasks:
                    shared["batch_pending_count"] = len(pending)
                    shared["batch_queue_settled"] = False
                    done, _still = await asyncio.wait(set(wait_tasks), return_when=asyncio.FIRST_COMPLETED)
                    failed = False
                    had_exception = False
                    done_slots = [wait_tasks[task] for task in done]
                    successes = 0
                    for task in done:
                        wait_tasks.pop(task, None)
                        if task.cancelled():
                            failed = True
                            continue
                        exc = task.exception()
                        if exc is not None:
                            had_exception = True
                            failed = True
                            logging.getLogger(__name__).error(
                                "SLAVA REG member failed: %s", type(exc).__name__)
                            continue
                        if task.result() is True:
                            successes += 1
                        else:
                            failed = True
                    if failed:
                        slots = done_slots + list(wait_tasks.values())
                        tasks = list(wait_tasks)
                        wait_tasks.clear()
                        await stop_tracked(slots, tasks)
                        if had_exception:
                            await publish("Ошибка очереди запуска", force=True)
                        return False
                    # Each success has already exited cleanly and sent its
                    # account.json inside wait_for_story_completion; refill
                    # the freed slot(s) immediately, in list order, while
                    # the remaining members keep playing.
                    for _ in range(successes):
                        if not pending or shared["stop_launch"]:
                            break
                        head = pending.pop(0)
                        slot = number + 1
                        number += 1
                        tracked_slots.append(slot)
                        shared["batch_pending_count"] = len(pending)
                        shared["batch_connecting_count"] = 1
                        entry = await launch_member(head, slot, 0, 0)
                        shared["batch_connecting_count"] = 0
                        if not isinstance(entry, dict):
                            slots = [slot] + list(wait_tasks.values())
                            tasks = list(wait_tasks)
                            wait_tasks.clear()
                            await stop_tracked(slots, tasks)
                            return False
                        task = asyncio.create_task(
                            wait_for_story_completion(entry, slot, entry["nick"], wave_no=None))
                        wait_tasks[task] = slot
            except asyncio.CancelledError:
                slots = list(tracked_slots)
                tasks = list(wait_tasks) + list(launch_tasks)
                wait_tasks.clear()
                launch_tasks.clear()
                try:
                    await stop_tracked(slots, tasks)
                except asyncio.CancelledError:
                    pass
                raise

            if shared["stop_launch"]:
                await publish("Запуск остановлен", force=True)
                return False
            shared["batch_pending_count"] = 0
            shared["batch_connecting_count"] = 0
            shared["batch_queue_settled"] = True
            await publish(f"Очередь запуска завершена (до {STORY_WAVE_SIZE} одновременно)", force=True)
            return True

        while pending and not shared["stop_launch"]:
            wave_batch = pending[:STORY_WAVE_SIZE]
            del pending[:len(wave_batch)]
            wave_no += 1
            slots = list(range(number + 1, number + len(wave_batch) + 1))
            number += len(wave_batch)
            shared["batch_pending_count"] = len(pending)
            shared["batch_connecting_count"] = len(wave_batch)
            shared["batch_queue_settled"] = False
            tasks = [
                asyncio.create_task(launch_member(head, slot, wave_no, idx))
                for idx, (head, slot) in enumerate(zip(wave_batch, slots))
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            shared["batch_connecting_count"] = 0
            wave_entries = [entries.get(slot) for slot in slots]
            if shared["stop_launch"]:
                await stop_entries(wave_entries)
                return False
            if any(not isinstance(result, dict) for result in results):
                for result in results:
                    if isinstance(result, Exception):
                        logging.getLogger(__name__).error(
                            "Story wave launch task failed: %s", type(result).__name__)
                await stop_entries(wave_entries)
                await publish("Очередь остановлена: не все аккаунты партии запущены. "
                              "Следующая волна не запущена.", force=True)
                return False

            async def wait_one(entry, slot):
                if not await wait_for_story_completion(entry, slot, entry["nick"], wave_no=wave_no):
                    raise WaveFailed

            completion_tasks = [
                asyncio.create_task(wait_one(entry, slot))
                for entry, slot in zip(wave_entries, slots)
            ]
            try:
                await asyncio.gather(*completion_tasks)
            except WaveFailed:
                for task in completion_tasks:
                    task.cancel()
                await asyncio.gather(*completion_tasks, return_exceptions=True)
                await stop_entries(wave_entries)
                return False
            except asyncio.CancelledError:
                for task in completion_tasks:
                    task.cancel()
                await asyncio.gather(*completion_tasks, return_exceptions=True)
                await stop_entries(wave_entries)
                return False
            except Exception as exc:
                logging.getLogger(__name__).error("Story wave completion failed: %s", type(exc).__name__)
                for task in completion_tasks:
                    task.cancel()
                await asyncio.gather(*completion_tasks, return_exceptions=True)
                await stop_entries(wave_entries)
                await publish("Ошибка очереди запуска", force=True)
                return False
            if shared["stop_launch"]:
                await stop_entries(wave_entries)
                return False
            await publish(f"✅ Партия #{wave_no}: все {len(slots)} аккаунтов прошли полную цепочку "
                          "и завершились с кодом 0.", force=True)

        if shared["stop_launch"]:
            await publish("Запуск остановлен", force=True)
            return False
        shared["batch_pending_count"] = 0
        shared["batch_connecting_count"] = 0
        shared["batch_queue_settled"] = True
        await publish(f"Очередь запуска завершена (партиями по {STORY_WAVE_SIZE})", force=True)
        return True

    try:
        pending = list(accounts)
        number = 0
        shared["batch_pending_count"] = len(pending)
        shared["batch_connecting_count"] = 0
        shared["batch_queue_settled"] = (len(pending) == 0)

        if story_waves:
            return await _run_story_waves(pending)

        if concurrency > 1:
            active_connects = {}
            fatal_stop_header = None
            queue_done_published = False
            wave_index = 0

            def _scan_dropped_entered_bots() -> int:
                nonlocal queue_done_published
                requeued_now = 0
                for slot_id, item in list(entries.items()):
                    target = shared.get("spawn_target")
                    if (
                        item.get("stop_requested")
                        or item.get("spawn_relogging")
                        or item.get("launch_pending")
                        or item.get("queued_retry")
                        or item.get("requeued")
                        or (target and item.get("spawn_ok_target") != target)
                    ):
                        continue
                    dead = item["process"].poll() is not None
                    if not dead:
                        continue
                    cur_state = read_state(item)
                    if cur_state in (
                        "authenticated",
                        "submitted",
                        "stopped",
                        "connection_rejected",
                        "client_update_required",
                        "nickname_taken",
                        "registration_required",
                        "auth_password_rejected",
                    ):
                        continue
                    retryable = item.get("entered") or cur_state == "server_loading"
                    if retryable:
                        item["requeued"] = True
                        item["queued_retry"] = True
                        pending.append((item["nick"], item.get("password"), True, slot_id, 0))
                        requeued_now += 1
                        queue_done_published = False
                        shared["batch_pending_count"] = len(pending)
                        shared["batch_queue_settled"] = False
                return requeued_now

            async def _connect_wave_item(head, stagger_idx: int, wave_no: int, wave_total: int, wave_stats: dict):
                nonlocal number, fatal_stop_header
                nick, password = head[0], head[1]
                use_existing = bool(len(head) > 2 and head[2])
                reuse_slot = head[3] if len(head) > 3 else None
                transient_retries = int(head[4]) if len(head) > 4 else 0
                nick_retries = int(head[5]) if len(head) > 5 else 0
                launch_mode = "existing" if use_existing else mode
                if stagger_idx > 0 and CBT2_WAVE_STAGGER_SEC > 0:
                    await asyncio.sleep(stagger_idx * CBT2_WAVE_STAGGER_SEC)
                if shared["stop_launch"] or fatal_stop_header is not None:
                    return
                snapshot = resource_snapshot(shared)
                if snapshot is not None and snapshot[-1] == 0:
                    fatal_stop_header = "Очередь остановлена: недостаточно свободной RAM с учётом резерва"
                    return
                if reuse_slot is not None:
                    my_num = int(reuse_slot)
                    prev_requeued = bool((entries.get(my_num) or {}).get("requeued"))
                else:
                    number += 1
                    my_num = number
                    shared["batch_attempted"] = number
                    prev_requeued = False
                active_connects[my_num] = nick
                shared["batch_connecting_count"] = len(active_connects)
                shared["batch_pending_count"] = len(pending)
                shared["batch_queue_settled"] = False
                entry = None
                try:
                    await publish(
                        f"🚀 Партия #{wave_no} ({wave_stats['entered']}/{wave_total} зашли, в процессе {len(active_connects)}): "
                        + ", ".join(f"#{n} {nk}" for n, nk in sorted(active_connects.items())),
                        force=False,
                    )
                    if shared["stop_launch"]:
                        return
                    try:
                        process, status = await asyncio.to_thread(
                            rakbot.launch, ip, port, nick, launch_mode, password, None, tutorial, **launch_options
                        )
                    except Exception as exc:
                        logging.getLogger(__name__).error("RakBot launch failed: %s", type(exc).__name__)
                        wave_stats["transient_drops"] += 1
                        if transient_retries < CBT2_TRANSIENT_RETRY_LIMIT:
                            pending.append((nick, password, use_existing, my_num, transient_retries + 1, nick_retries))
                            shared["batch_pending_count"] = len(pending)
                        return
                    entry = {
                        "process": process, "status": status, "nick": nick,
                        "endpoint": f"{ip}:{port}", "proxy": False,
                        "proxy_slot": None, "proxy_label": "напрямую",
                        "mode": launch_mode, "password": password, "tutorial_enabled": tutorial,
                        "launch_pending": True, "queued_retry": False,
                        "requeued": prev_requeued,
                        "transient_retries": transient_retries,
                    }
                    if promo_batch:
                        entry["promo_batch"] = True
                        entry["promo_unlimited"] = unlimited
                        entry["promo_original_nick"] = promo_origins.get(nick, nick)
                    entries[my_num] = entry
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + 65.0
                    auth_since = None
                    terminal_state = None
                    while not shared["stop_launch"] and process.poll() is None:
                        await publish(
                            f"🚀 Партия #{wave_no} ({wave_stats['entered']}/{wave_total} зашли 100%, ждём {len(active_connects)}): "
                            + ", ".join(f"#{n} {nk}" for n, nk in sorted(active_connects.items())),
                            force=False,
                        )
                        st_info = read_state_info(entry)
                        state = st_info.get("state", "connecting")
                        if world_evidence(st_info):
                            entry["entered"] = True
                            entry["account_ready"] = True
                            wave_stats["entered"] += 1
                            if shared.get("follow_target") or shared.get("repeat_target"):
                                broadcast_manage(shared)
                            break
                        if state in ("authenticated", "submitted"):
                            entry["entered"] = True
                            entry["account_ready"] = True
                            if auth_since is None:
                                auth_since = loop.time()
                            # Wait for full 100% world entry (`in_world=True`) before releasing the wave
                            # (shorter settle cap when no further waves are queued behind this one).
                            world_wait_cap = 8.0 if pending else 0.35
                            if loop.time() - auth_since >= world_wait_cap:
                                wave_stats["entered"] += 1
                                if shared.get("follow_target") or shared.get("repeat_target"):
                                    broadcast_manage(shared)
                                break
                        elif state in LAUNCH_TERMINAL_STATES:
                            terminal_state = state
                            await stop_process(entry)
                            break
                        if loop.time() >= deadline:
                            entry["launch_timeout"] = True
                            await stop_process(entry)
                            break
                        await asyncio.sleep(0.25)

                    if not shared["stop_launch"] and not entry.get("entered") and not entry.get("stop_requested"):
                        end_state = terminal_state or read_state(entry)
                        replacement = replacement_registration_nick(entry, nick_retries, end_state)
                        if replacement:
                            entry["queued_retry"] = True
                            pending.append((replacement, password, False, my_num, 0, nick_retries + 1))
                            shared["batch_pending_count"] = len(pending)
                            await publish(f"Ник {nick} занят на сервере. Бот #{my_num} пробует RP-ник {replacement}.")
                            return
                        is_transient = (
                            entry.get("launch_timeout")
                            or end_state in TRANSIENT_PRE_ENTRY_STATES
                        ) and end_state not in (
                            "connection_rejected",
                            "client_update_required",
                            "nickname_taken",
                            "registration_required",
                            "auth_password_rejected",
                        )
                        if is_transient:
                            wave_stats["transient_drops"] += 1
                            if transient_retries < CBT2_TRANSIENT_RETRY_LIMIT:
                                entry["queued_retry"] = True
                                pending.append((
                                    nick,
                                    password,
                                    bool(entry.get("account_ready") or use_existing),
                                    my_num,
                                    transient_retries + 1,
                                    nick_retries,
                                ))
                                shared["batch_pending_count"] = len(pending)
                finally:
                    if entry is not None:
                        entry.pop("launch_pending", None)
                    active_connects.pop(my_num, None)
                    shared["batch_connecting_count"] = len(active_connects)
                    shared["batch_pending_count"] = len(pending)
                    if not pending and not active_connects:
                        shared["batch_queue_settled"] = True

            while True:
                requeued_cnt = _scan_dropped_entered_bots()
                if requeued_cnt > 0:
                    await publish(
                        f"🔁 Возвращено в очередь вылетевших аккаунтов: {requeued_cnt} (зайдут повторно тем же ником)",
                        force=True,
                    )

                if shared["stop_launch"] or fatal_stop_header is not None:
                    if fatal_stop_header is not None and not shared["stop_launch"]:
                        await publish(fatal_stop_header, force=True)
                        return
                    break

                if pending:
                    wave_batch = []
                    while pending and len(wave_batch) < concurrency:
                        wave_batch.append(pending.pop(0))
                    wave_index += 1
                    shared["batch_pending_count"] = len(pending)
                    shared["batch_queue_settled"] = False
                    wave_stats = {"entered": 0, "transient_drops": 0}
                    wave_tasks = [
                        asyncio.create_task(
                            _connect_wave_item(item_head, idx, wave_index, len(wave_batch), wave_stats)
                        )
                        for idx, item_head in enumerate(wave_batch)
                    ]
                    # Strictly wait until ALL bots in this wave of 5 enter 100% (or finish) before launching next wave!
                    await asyncio.gather(*wave_tasks, return_exceptions=True)

                    if shared["stop_launch"] or fatal_stop_header is not None:
                        if fatal_stop_header is not None and not shared["stop_launch"]:
                            await publish(fatal_stop_header, force=True)
                            return
                        break

                    _scan_dropped_entered_bots()
                    if pending and CBT2_WAVE_COOLDOWN_SEC > 0:
                        drops = wave_stats["transient_drops"]
                        cooldown = min(
                            CBT2_WAVE_MAX_BACKOFF_SEC,
                            CBT2_WAVE_COOLDOWN_SEC + (drops * 1.5 if drops > 0 else 0.0),
                        )
                        cd_deadline = asyncio.get_running_loop().time() + cooldown
                        cd_reason = (
                            f"⏳ Анти-флуд пауза {cooldown:.1f} сек. после партии #{wave_index} (переподключений: {drops})…"
                            if drops > 0
                            else f"⏳ Пауза {cooldown:.1f} сек. после партии #{wave_index} ({wave_stats['entered']}/{len(wave_batch)} зашли 100%)…"
                        )
                        await publish(cd_reason, force=False)
                        while not shared["stop_launch"]:
                            rem = cd_deadline - asyncio.get_running_loop().time()
                            if rem <= 0:
                                break
                            await asyncio.sleep(min(0.25, rem))
                    continue

                shared["batch_pending_count"] = 0
                shared["batch_connecting_count"] = 0
                shared["batch_queue_settled"] = True
                if not any(item["process"].poll() is None for item in entries.values()):
                    break
                if not queue_done_published:
                    queue_done_published = True
                    await publish(f"Очередь запуска завершена (партиями по {concurrency})", force=True)
                await asyncio.sleep(1.0)

            await publish("Запуск остановлен" if shared["stop_launch"] else "Очередь запуска завершена", force=True)
            return

        while True:
            # A story account that dies without confirmation must stop the
            # queue, never be requeued behind other accounts.
            if mode in ("existing", "auto") and not sequential_finish:
                for item in list(entries.values()):
                    target = shared.get("spawn_target")
                    if (item.get("stop_requested") or item.get("spawn_relogging")
                            or (target and item.get("spawn_ok_target") != target)):
                        continue
                    dead = item["process"].poll() is not None
                    state = read_state(item)
                    if tutorial and state == "stopped":
                        continue
                    retryable = item.get("entered") or state == "server_loading"
                    if retryable and dead and not item.get("requeued"):
                        item["requeued"] = True
                        pending.append((item["nick"], item.get("password"), True))
                        shared["batch_pending_count"] = len(pending)
                        shared["batch_queue_settled"] = False
                        await publish(f"🔁 Аккаунт {item['nick']} вылетел — тот же аккаунт идёт в конец очереди, "
                                      "новый создавать не нужно")
            if shared["stop_launch"]:
                break
            if not pending:
                shared["batch_pending_count"] = 0
                shared["batch_connecting_count"] = 0
                shared["batch_queue_settled"] = True
                if sequential_finish or mode not in ("existing", "auto") or not any(
                        item["process"].poll() is None for item in entries.values()):
                    # For story accounts, confirmed completion is the finish
                    # condition; never wait for an ordinary process exit here.
                    break
                await asyncio.sleep(2)
                continue
            head = pending.pop(0)
            shared["batch_pending_count"] = len(pending)
            shared["batch_connecting_count"] = 1
            shared["batch_queue_settled"] = False
            nick, password = head[0], head[1]
            # Возврат в очередь — тот же аккаунт: логин, а не новая регистрация.
            launch_mode = "existing" if (len(head) > 2 and head[2]) else mode
            number += 1
            if number > 1 and not shared["stop_launch"]:
                deadline = asyncio.get_running_loop().time() + bot_launch_gap_sec()
                while not shared["stop_launch"]:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    await publish(f"Следующий бот #{number} через {math.ceil(remaining)} сек.")
                    await asyncio.sleep(min(1, max(0, deadline - asyncio.get_running_loop().time())))
            snapshot = resource_snapshot(shared)
            if snapshot is not None and snapshot[-1] == 0:
                await publish("Очередь остановлена: недостаточно свободной RAM с учётом резерва")
                return
            direct_only = brversion.is_direct_only_endpoint(ip, port)
            tried = set()
            slot = {"index": 0, "address": None, "used": 0, "label": "напрямую"} if direct_only else None
            while not direct_only and not shared["stop_launch"]:
                slot = pick_proxy(shared, exclude=tried)
                if slot is None or slot["address"] is None:
                    break
                results = None
                for attempt in (1, 2):
                    await publish(f"Проверка SOCKS5 перед ботом #{number} — {slot['label']}"
                                  + (" (повтор — не спешу списывать)" if attempt == 2 else ""))
                    results = await asyncio.to_thread(configured_test, slot["address"])
                    if len(results) == 4 and all(line.startswith("✅") for line in results):
                        break
                if len(results) == 4 and all(line.startswith("✅") for line in results):
                    break
                tried.add(slot["address"])
                await publish(f"Прокси {slot['label']} не прошёл UDP-проверку и после повтора — пробую следующий")
            if shared["stop_launch"]:
                break
            if slot is None:
                if proxy_enabled() and shared.get("auto_proxy_refreshes", 0) < 2:
                    shared["auto_proxy_refreshes"] = shared.get("auto_proxy_refreshes", 0) + 1
                    await publish("🔄 Пул прокси исчерпался в середине очереди — автоматически ищу "
                                  "бесплатные прокси и продолжу запуск…")
                    source_state = {}
                    candidates = await asyncio.to_thread(free_proxies.gather, source_state)
                    state = {"done": 0, "total": 0, "passed": []}
                    passed = await asyncio.to_thread(
                        free_proxies.verify, candidates,
                        free_proxies.udp_check_factory(configured_test), state,
                        time.monotonic() + 120, None, 25)
                    existing = proxy_pool()
                    pings = proxy_pings()
                    added = []
                    for address, ping_ms in sorted(passed, key=lambda item: item[1]):
                        normalized = normalize_proxy(address)
                        pings[normalized] = ping_ms
                        if normalized not in existing and normalized not in added:
                            added.append(normalized)
                    if added:
                        save_settings(proxy_pool=existing + added, proxy_pings=pings)
                        await publish(f"🔄 Автопоиск: добавлено {len(added)} прокси с рабочим UDP "
                                      f"(пинг каждого учтён, но на выбор не влияет) — "
                                      f"продолжаю очередь с тем же аккаунтом")
                        pending.insert(0, (nick, password))
                        shared["batch_pending_count"] = len(pending)
                        shared["batch_connecting_count"] = 0
                        continue
                    await publish("🔄 Автопоиск не нашёл ни одного прокси с рабочим UDP")
                if proxy_enabled() and not proxy_pool():
                    await publish(f"Очередь остановлена: своё IP занято ({proxy_cap()}), "
                                  "прокси не найдены. Нажми «🆓 Найти прокси» в настройках "
                                  "или останови работающих ботов")
                elif tried:
                    await publish(f"Очередь остановлена: ни один из {len(proxy_slots())} адресов "
                                  "не прошёл UDP-проверку")
                else:
                    await publish(f"Очередь остановлена: все IP заняты (своё + прокси, "
                                  f"лимит {proxy_cap()} на IP). "
                                  "Останови работающих ботов или добавь прокси через «🆓 Найти прокси»")
                return
            proxy = slot["address"]
            nick_limit = PROMO_NICK_RETRY_LIMIT if promo_batch else STORY_NICK_RETRY_LIMIT
            for nick_retries in range(nick_limit + 1):
                await publish(f"Подключение бота #{number} — {nick} ({slot['label']}), в пакете {len(accounts)} акк.")
                if shared["stop_launch"]:
                    break
                shared["batch_attempted"] = number
                try:
                    process, status = await asyncio.to_thread(
                        rakbot.launch, ip, port, nick, launch_mode, password, proxy, tutorial, **launch_options
                    )
                except Exception as exc:
                    logging.getLogger(__name__).error("RakBot launch failed: %s", type(exc).__name__)
                    if sequential_finish:
                        await publish(f"Очередь остановлена: не удалось запустить аккаунт {number} — {nick}. "
                                      "Следующий аккаунт не запущен.", force=True)
                        return
                    break
                else:
                    entry = {"process": process, "status": status, "nick": nick,
                             "endpoint": f"{ip}:{port}", "proxy": bool(proxy),
                             "proxy_slot": slot["address"], "proxy_label": slot["label"],
                             "mode": launch_mode, "password": password, "tutorial_enabled": tutorial,
                             "launch_pending": True}
                    if promo_batch:
                        entry["promo_batch"] = True
                        entry["promo_unlimited"] = unlimited
                        entry["promo_original_nick"] = promo_origins.get(nick, nick)
                    entries[number] = entry
                    deadline = asyncio.get_running_loop().time() + 60
                    terminal_state = None
                    while not shared["stop_launch"] and process.poll() is None:
                        await publish(f"Подключение бота #{number} — {nick}")
                        state = read_state(entry)
                        if state in ("authenticated", "submitted"):
                            entry["entered"] = True
                            entry["account_ready"] = True
                            break
                        if state in LAUNCH_TERMINAL_STATES:
                            terminal_state = state
                            await stop_process(entry)
                            break
                        if asyncio.get_running_loop().time() >= deadline:
                            entry["launch_timeout"] = True
                            await stop_process(entry)
                            break
                        await asyncio.sleep(1)
                    entry.pop("launch_pending", None)
                    if sequential_finish:
                        if shared["stop_launch"]:
                            break
                        confirmed = story_account_completed(entry)
                        replacement = None
                        if not entry.get("entered") and not confirmed:
                            end_state = terminal_state or read_state(entry)
                            # A generated story nick may be retried, but only
                            # for this same account; never skip to the next nick.
                            replacement = replacement_registration_nick(entry, nick_retries, end_state)
                        if replacement is not None:
                            entry["stop_requested"] = True
                            await stop_process(entry)
                            await publish(f"Ник {nick} занят на сервере. Бот #{number} пробует RP-ник {replacement}.")
                            nick = replacement
                            await asyncio.sleep(bot_launch_gap_sec())
                            continue
                        if not entry.get("entered") and not confirmed:
                            entry["stop_requested"] = True
                            if process.poll() is None:
                                try:
                                    await stop_process(entry)
                                except Exception as exc:
                                    logging.getLogger(__name__).warning(
                                        "Failed to stop unconfirmed story client: %s", type(exc).__name__)
                            await publish(f"Очередь остановлена: аккаунт {number} — {nick} не прошёл сюжет до входа. "
                                          "Следующий аккаунт не запущен.", force=True)
                            return
                        if not await wait_for_story_completion(entry, number, nick):
                            return
                        break
                    end_state = terminal_state or read_state(entry)
                    replacement = replacement_registration_nick(entry, nick_retries, end_state)
                    if replacement is None:
                        break
                    await stop_process(entry)
                    await publish(f"Ник {nick} занят на сервере. Бот #{number} пробует RP-ник {replacement}.")
                    nick = replacement
                    await asyncio.sleep(bot_launch_gap_sec())
            shared["batch_connecting_count"] = 0
            shared["batch_pending_count"] = len(pending)
            if not pending:
                shared["batch_queue_settled"] = True
        await publish("Запуск остановлен" if shared["stop_launch"] else "Очередь запуска завершена")
    except Exception as exc:
        logging.getLogger(__name__).error("Batch launch failed: %s", type(exc).__name__)
        await publish("Ошибка очереди запуска")
    finally:
        shared["batch_pending_count"] = 0
        shared["batch_connecting_count"] = 0
        shared["batch_queue_settled"] = True
        accounts.clear()
        if tutorial:
            await send_story_batch_report(progress, entries, ip, port)


async def cancel_launch(shared):
    shared["stop_launch"] = True
    shared["spawn_target"] = None
    spawn_task = shared.get("spawn_task")
    if spawn_task is not None and not spawn_task.done():
        await spawn_task
    task = shared.get("launch_task")
    if task is not None and not task.done():
        await task
    loop = shared.get("promo_loop")
    if loop is not None and not loop.done() and loop is not asyncio.current_task():
        # The loop stops itself on stop_launch; never let «Остановить всех» hang on it.
        await asyncio.wait({loop}, timeout=90)



async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE, page=0) -> None:
    if not allowed(update) or update.effective_chat is None or update.effective_chat.type != "private":
        return
    entries = bots(context)
    if context.args:
        entry = selected_bot(context, context.args)
        if entry is None:
            await show_screen(update, "Укажите номер бота из /status.", reply_markup=menu())
            return
        number = next(number for number, item in entries.items() if item is entry)
        await show_screen(update, format_private_status(number, entry), parse_mode="HTML", reply_markup=bot_keyboard(context, number, entry))
        return
    shared = context.bot_data
    if not entries and not shared.get("batch_total"):
        await show_screen(update, "RakBot не запущен. /start — подключение.", reply_markup=menu())
        return
    items = list(entries.items())
    last_page = max(0, (len(items) - 1) // 20)
    page = min(max(0, page), last_page)
    rows = []
    for number, entry in items[page * 20:(page + 1) * 20]:
        snapshot = read_state_info(entry)
        icon = "🔴" if entry["process"].poll() is not None else "🟢" if world_evidence(snapshot) or snapshot.get("state") == "authenticated" else "🟡"
        rows.append([(f"{icon} #{number} — {entry['nick']}", f"b:{shared['batch']}:{number}:status")])
    navigation = []
    if page:
        navigation.append(("◀", f"status:page:{page - 1}"))
    if page < last_page:
        navigation.append(("▶", f"status:page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([("🎛 Управление", "manage")])
    rows.append([("🔄 Обновить", f"status:page:{page}"), ("↩ Меню", "menu")])
    body = "📊 Статус ботов\n\n🌐 Подключения\n" + batch_summary(shared) + "\n\n📈 Ресурсы\n" + resource_summary(shared) + memory_summary(shared) + "\n\nВыберите бота для просмотра аккаунта и обучения."
    if last_page:
        body += f"\nСтраница {page + 1}/{last_page + 1}"
    await show_screen(update, body, reply_markup=keyboard(rows))


def bot_keyboard(context, number, entry):
    prefix = f"{context.bot_data['batch']}:{number}"
    details = read_status(entry)
    rows = [[("🔄 Обновить", f"b:{prefix}:status"), ("📋 Логи", f"b:{prefix}:logs")]]

    rows.append([("🎮 Управление", f"b:{prefix}:control")])
    cbt2_info = (details or {}).get("cbt2_setup")
    if is_cbt2_entry(entry) or (isinstance(cbt2_info, dict) and cbt2_info.get("enabled")):
        rows.append([("📋 Лог автопрокачки", f"b:{prefix}:cbt2_logs")])
    if entry.get("tutorial_enabled"):
        rows.append([("📋 Этапы обучения", f"b:{prefix}:tutorial")])
    if entry["process"].poll() is None:
        if entry.get("tutorial_enabled") and details.get("story_source"):
            command = "tutorial_resume" if details.get("story_paused") else "tutorial_pause"
            label = "▶ Продолжить сюжет" if details.get("story_paused") else "⏸ Пауза сюжета"
            rows.append([(label, f"b:{prefix}:{command}")])
            rows.append([("Пикап", f"b:{prefix}:tutorial_pickup"),
                         ("Взаимодействие", f"b:{prefix}:tutorial_interact")])
        active = context.bot_data.get("message_bot") == number and message_running(context.bot_data)
        rows.append([(("⏹ Стоп автотекста" if active else "▶ Автотекст"), f"b:{prefix}:autotext")])
        rows.append([("⏹ Остановить", f"b:{prefix}:stop")])
        options = (details or {}).get("spawn_options")
        if isinstance(options, list):
            for item in options:
                if type(item) is int and 0 <= item <= 999999999:
                    rows.append([(f"Спавн {item}", f"b:{prefix}:spawn:{item}")])
    rows.append([("↩ Все боты", "status"), ("↩ Меню", "menu")])
    return keyboard(rows)


def read_bot_account(entry):
    account = getattr(entry.get("process"), "account_snapshot", None)
    if not isinstance(account, dict):
        try:
            account = json.loads(entry["status"].with_name("account.json").read_text())
        except (OSError, ValueError, AttributeError, KeyError):
            return {}
    return account if isinstance(account, dict) else {}


def format_private_status(number, entry):
    headings = ("🤖 Бот #", "🌐 Подключение", "📚 Дядя Слава", "💎 Автопрокачка CBT2", "👤 Персонаж", "🔎")
    text = "\n".join(f"<b>{escape(line)}</b>" if line.startswith(headings) else escape(line)
                     for line in format_status(number, entry).splitlines())
    account = read_bot_account(entry)
    password = account.get("password")
    if account.get("nick") != entry["nick"] or not isinstance(password, str) or not password:
        password_line = "Пароль: недоступен"
    else:
        password_line = 'Пароль: "<tg-spoiler>' + escape(password) + '</tg-spoiler>"'
    return text.replace("\n<b>🌐 Подключение</b>", "\n" + password_line + "\n\n<b>🌐 Подключение</b>", 1)


def world_evidence(details):
    if details.get("state") not in ("authenticated", "submitted"):
        return False
    if "in_world" in details:
        return details["in_world"] is True
    # Compatibility with snapshots from workers started before this update.
    return details.get("position") is not None and (
        bool(details.get("tutorial_task")) or
        any(isinstance(line, str) and line.startswith("Задание: ") for line in (details.get("screen_text") or []))
    )


def tutorial_summary(details, enabled):
    state = details.get("tutorial")
    if not enabled:
        return "📚 Дядя Слава\n" + {
            "confirmation_sent": "Отправлено подтверждение пропуска",
            "skip_attempted": "Запрошен пропуск обучения",
            "skip_error": "Ошибка пропуска обучения",
            "confirmation_failed": "Ошибка подтверждения пропуска",
        }.get(state, "Автопрохождение выключено")
    stage = details.get("tutorial_stage")
    lines = ["📚 Дядя Слава"]
    if stage:
        lines.append(f"Этап {stage}/30 · {details.get('tutorial_task') or 'Ожидание цели'}")
    if route := progress_text(details.get("route_progress")):
        lines.append(route)
    if action := details.get("story_action_status"):
        lines.append(action)
    lines.append({"waiting_quest": "Ожидаем задание", "completed": "Получено уведомление о награде",
                  "manual_stage": "Ручное управление до следующей цели",
                  "failed": "Прохождение остановлено", "unknown": "Неизвестная цель"}.get(state, "Выполняется"))
    if trace := details.get("tutorial_trace"):
        lines.append(str(trace[-1])[:180])
    return "\n".join(lines)


def format_status(number, entry):
    process = entry["process"]
    details = read_status(entry)
    state = details.get("state", "connecting")
    alive = process.poll() is None
    in_world = alive and world_evidence(details)
    labels = {
        "connecting": "Устанавливается соединение",
        "idle": "Ожидается авторизация",
        "registering": "Регистрация персонажа",
        "logging_in": "Авторизация",
        "authenticated": "Вход подтверждён протоколом",
        "submitted": "Регистрация отправлена",
        "closed": "Диалог авторизации закрыт",
        "timeout": "Тайм-аут авторизации",
        "connection_failed": "Не удалось подключиться",
        "handshake_timeout": "Тайм-аут рукопожатия",
        "connection_rejected": "Соединение отклонено",
        "client_update_required": "Сервер требует обновить версию клиента",
        "transport_error": "Ошибка сетевого транспорта",
        "server_timeout": "Сервер перестал присылать пакеты",
        "disconnected": "Соединение потеряно",
        "stopped": "Остановлен",
        "error": "Ошибка движка",
        "registration_required": "Требуется регистрация",
        "auth_password_rejected": "Сервер отклонил пароль",
        "nickname_taken": "Ник уже занят",

        "kicked": "Сервер разорвал соединение",

    }
    if not alive and entry.get("promo_completed"):
        heading = "✅ Награда получена, бот вышел из игры"
    elif not alive:
        heading = f"🔴 Процесс завершён (код {process.returncode})"
    elif in_world:
        heading = "🟢 В игре — получены координаты и игровые задания"
    elif state == "authenticated":
        heading = "🟢 Авторизован — ожидаются игровые данные"
    elif state in ("idle", "registering", "logging_in", "submitted"):
        heading = "🟡 Соединение установлено — ожидание игровых данных"
    elif state in ("connecting",):
        heading = "🟡 Подключение"
    else:
        heading = "🔴 " + labels.get(state, "Неизвестное состояние")
    route = entry.get("proxy_label") or ("SOCKS5" if entry.get("proxy") else "напрямую")
    lines = [f"🤖 Бот #{number}", f"Ник: {entry['nick']}", f"Сервер: {entry['endpoint']}",
             "🌐 Подключение", heading, "Транспорт: " + route,
             "Авторизация: " + labels.get(state, "Неизвестное состояние")]
    if state == "submitted" and in_world:
        lines[-1] += " (игровые данные уже получены)"
    if entry.get("spawn_note"):
        lines.append("🚉 " + entry["spawn_note"])
    if details.get("spawn_queued") and not in_world:
        lines.append("Запрос спавна передан движку")
    if details.get("spawn_options") is not None:
        lines.append("Выбор спавна: " + json.dumps(details["spawn_options"], ensure_ascii=False)[:500])
    failure = details.get("failure")
    if isinstance(failure, dict):
        lines.append(f"Ошибка: {failure.get('stage', '?')} — {failure.get('reason', '?')}"[:350])
    if entry.get("launch_timeout"):
        lines.append("Превышено время ожидания входа (60 сек.)")

    promo = entry.get("promo_completed") or details.get("promo")
    if entry.get("promo_batch") or isinstance(promo, dict):
        lines.extend(["", "🎁 Промо-М67 · " + PROMO_CODE + (" · ♾ Безлимит" if entry.get("promo_unlimited") else "")])
        if isinstance(promo, dict):
            lines.append(str(promo.get("stage") or "Обработка промокода"))
            if promo.get("status") == "ok":
                names = [str(item.get("name") or f"Приз #{item.get('award_id')}")
                         for item in promo.get("rewards", []) if isinstance(item, dict)]
                lines.append("Получено: " + (", ".join(names) or "награда кейса"))
            elif promo.get("status") == "error":
                lines.append("Ошибка: " + str(promo.get("error") or "действие не завершено")[:300])
        elif not alive:
            lines.append("Игровой клиент остановился до запуска промокода")
        elif entry.get("promo_error"):
            lines.append("Ошибка: " + entry["promo_error"])
        elif entry.get("promo_queued"):
            lines.append("Запрос передан игровому клиенту")
        else:
            lines.append("Ожидание входа в игру")
    else:
        lines.extend(["", tutorial_summary(details, entry.get("tutorial_enabled"))])
    cbt2_info = details.get("cbt2_setup")
    if isinstance(cbt2_info, dict) and cbt2_info.get("enabled"):
        lines.extend(["", "💎 Автопрокачка CBT2", str(cbt2_info.get("summary") or "выполняется")])
        if cbt2_info.get("failed_stage") or cbt2_info.get("failed_reason"):
            fail_label = cbt2_info.get("failed_stage_label") or cbt2_info.get("failed_stage") or "неизвестно"
            lines.append(f"❌ На каком моменте упал: {fail_label}")
            if cbt2_info.get("failed_reason"):
                lines.append(f"Причина: {cbt2_info['failed_reason']}")
    character = details.get("character") or {}
    coords = character.get("position") or details.get("position")
    if character or coords is not None:
        lines.extend(["", "👤 Персонаж"])
        if isinstance(coords, list) and len(coords) == 3 and all(isinstance(v, (int, float)) for v in coords):
            best = stations.nearest_station(coords)
            if best[1] <= stations.SPAWN_RADIUS:
                lines.append(f"Вокзал: {best[0]} (~{int(best[1])} м от центра)")
            else:
                lines.append(f"Вокзал: вне вокзалов (ближайший — {best[0]}, {int(best[1])} м)")
        if character.get("level") is not None:
            lines.append(f"Уровень: {character['level']}")
        if character.get("health") is not None:
            lines.append(f"Здоровье: {character['health']}")
        if character.get("money") is not None:
            lines.append(f"Баланс: {character['money']}")
    if alive:
        rss = bot_memory_kib(process)
        if rss is not None:
            lines.extend(["", f"📈 RAM бота: ~{rss / 1024:.1f} МиБ"])
    return "\n".join(lines)


def read_state_info(entry):
    proc = entry.get("process")
    mem_state = getattr(proc, "state_snapshot", None)
    if isinstance(mem_state, dict):
        return mem_state
    path = entry["status"].with_name("state.json")
    if not path.is_file():
        path = entry["status"]
    try:
        info = path.stat()
        stamp = (path, info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        return {"state": "connecting"}
    cached = entry.get("state_cache")
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        state = json.loads(path.read_text())
        if not isinstance(state, dict):
            return {"state": "connecting"}
    except (OSError, ValueError, AttributeError):
        return {"state": "connecting"}
    if "in_world" not in state and path.name == "state.json" and state.get("state") in ("submitted", "authenticated"):
        details = read_status(entry)
        state["in_world"] = world_evidence(details)
        # Legacy worker snapshots can change without rewriting state.json.
        return state
    entry["state_cache"] = (stamp, state)
    return state


def read_state(entry):
    return read_state_info(entry).get("state", "connecting")


def read_status(entry):
    if not isinstance(entry, dict):
        return {}
    proc = entry.get("process")
    snap_fn = getattr(proc, "get_status_snapshot", None)
    if callable(snap_fn):
        snap = snap_fn()
        if isinstance(snap, dict):
            return snap
    mem_status = getattr(proc, "status_snapshot", None)
    if isinstance(mem_status, dict):
        return mem_status
    path = entry.get("status")
    if path is None:
        return {}
    try:
        info = path.stat()
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        return {}
    cached = entry.get("status_cache")
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        parsed = json.loads(path.read_text())
        if not isinstance(parsed, dict):
            return {}
        entry["status_cache"] = (stamp, parsed)
        return parsed
    except (OSError, ValueError, KeyError):
        return {}


async def mapexport_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    endpoint = map_capture.configured_endpoint()
    if not endpoint:
        await update.effective_message.reply_text("Укажите разрешённый тестовый сервер в BOT_MAP_CAPTURE_ENDPOINT (IP:порт) и перезапустите приложение.")
        return
    with TemporaryDirectory() as tmp:
        output = Path(tmp) / "map_objects.zip"
        try:
            counts = await asyncio.to_thread(map_capture.export_map, rakbot.DATA, endpoint, output)
        except (OSError, map_capture.sqlite3.Error):
            await update.effective_message.reply_text("Не удалось прочитать базу карты.")
            return
        if counts is None:
            await update.effective_message.reply_text("Данных пока нет. Войдите существующим аккаунтом на разрешённый сервер.")
            return
        with output.open("rb") as document:
            await update.effective_message.reply_document(
                document=document, filename=output.name,
                caption=f"3D-тексты: {counts['labels']} | Пикапы: {counts['pickups']}\nТолько объекты, полученные при стриминге карты."
            )


async def logs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    entries = bots(context)
    note = ""
    if context.args:
        entry = selected_bot(context, context.args)
        if entry is None:
            await show_screen(update, "Укажите /logs НОМЕР_БОТА. Номера доступны в /status.")
            return
    elif entries:
        entry = entries[max(entries)]
        note = "Показаны логи последнего бота. Для другого: /logs НОМЕР (номера — в /status).\n\n"
    else:
        await show_screen(update, "Укажите /logs НОМЕР_БОТА. Номера доступны в /status.")
        return
    status = read_status(entry)
    events = status.get("events", [])
    engine_log = status.get("engine_log", [])
    cbt2_info = status.get("cbt2_setup")
    body = "\n".join(events) if events else "Событий пока нет."
    if isinstance(cbt2_info, dict) and cbt2_info.get("enabled"):
        body += "\n\n— автопрокачка CBT2 —\n" + format_cbt2_upgrade_log(cbt2_info)
    if engine_log:
        body += "\n\n— журнал движка (рукопожатие/сеть) —\n" + "\n".join(engine_log)
    number = next(number for number, item in entries.items() if item is entry)
    await show_long_screen(update, f"📋 Логи — #{number} {entry['nick']}",
                           note + body,
                           bot_keyboard(context, number, entry))


async def spawn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    args = context.args
    entry = selected_bot(context, args[:-1]) if args else None
    if entry is None or entry["process"].poll() is not None:
        await show_screen(update, "Укажите /spawn НОМЕР_БОТА ID. Номера доступны в /status.")
        return
    options = read_status(entry).get("spawn_options")
    if not isinstance(options, list):
        await show_screen(update, "Сервер пока не прислал меню выбора спавна.")
        return
    ids = [item for item in options if type(item) is int]
    if not re.fullmatch(r"[0-9]{1,9}", args[-1]) or int(args[-1]) not in ids:
        await show_screen(update, "Используйте /spawn НОМЕР_БОТА ID из числовых вариантов меню. /status — посмотреть меню.")
        return
    spawn_id = int(args[-1])
    proc = entry.get("process")
    enq_spawn = getattr(proc, "enqueue_spawn", None)
    if callable(enq_spawn):
        enq_spawn(spawn_id)
    else:
        path = entry["status"].with_name("spawn_request.json")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"id": spawn_id}))
        tmp.replace(path)
    number = next(number for number, item in bots(context).items() if item is entry)
    await show_screen(update, "Выбор передан движку.", reply_markup=bot_keyboard(context, number, entry))


async def stop_process(data):
    process = data.get("process")
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, 5)
        except TimeoutExpired:
            process.kill()
            await asyncio.to_thread(process.wait)


async def stop_all_processes(entries_iter):
    """Signal all active bots to stop simultaneously, then wait in one thread-pool worker (zero executor starvation)."""
    active_procs = []
    for item in entries_iter:
        item["stop_requested"] = True
        proc = item.get("process")
        if proc is not None and proc.poll() is None:
            proc.terminate()
            active_procs.append(proc)
    if not active_procs:
        return

    def _wait_all():
        deadline = time.monotonic() + 5.0
        for proc in active_procs:
            rem = max(0.02, deadline - time.monotonic())
            try:
                proc.wait(rem)
            except TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(0.5)
                except Exception:
                    pass

    await asyncio.to_thread(_wait_all)


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    entries = bots(context)
    if context.args:
        entry = selected_bot(context, context.args)
        if entry is None:
            await show_screen(update, "Укажите номер бота из /status.")
            return
        if context.bot_data.get("message_bot") in entries and entries[context.bot_data["message_bot"]] is entry:
            stop_messages(context.bot_data)
        entry["stop_requested"] = True
        await stop_process(entry)
        number = next(number for number, item in entries.items() if item is entry)
        await show_screen(update, f"⏹ Бот #{number} — {entry['nick']} остановлен.", reply_markup=bot_keyboard(context, number, entry))
        return
    stop_messages(context.bot_data)
    await cancel_launch(context.bot_data)
    await stop_all_processes(list(entries.values()))
    context.user_data.pop("step", None)
    await show_screen(update, "Все RakBot остановлены.", reply_markup=menu())


def control_keyboard(prefix):
    return keyboard([
        [("📝 Текст", f"b:{prefix}:text"), ("🔘 Кнопки", f"b:{prefix}:buttons")],
        [("💬 Чат / команды", f"b:{prefix}:chat"), ("🚶 Ходьба", f"b:{prefix}:walk")],
        [("🛑 Стоп движения", f"b:{prefix}:halt"), ("📍 Координаты", f"b:{prefix}:coords")],
        [("📋 Диалоги", f"b:{prefix}:dialog"), ("👤 Персонаж", f"b:{prefix}:character")],
        [("👥 Игроки", f"b:{prefix}:players"), ("🎒 Инвентарь", f"b:{prefix}:inventory")],
        [("🔧 Интерфейсы", f"b:{prefix}:interfaces")],
        [("↩ К боту", f"b:{prefix}:status"), ("↩ Меню", "menu")],
    ])


async def queue_control(update, context, entry, number, action, value=None, dialog=None, snapshot=None):
    prefix = f"{context.bot_data['batch']}:{number}"
    markup = control_keyboard(prefix)
    proc = entry["process"]
    if proc.poll() is not None:
        await show_screen(update, "Процесс не работает.", reply_markup=markup)
        return
    job = {"action": action, "value": value, "time": time.time()}
    if dialog:
        job.update(dialog_id=dialog.get("dialog_id"), dialog_updated=dialog.get("updated_at"))
    enq = getattr(proc, "enqueue_control", None)
    if callable(enq):
        if not enq(job):
            await show_screen(update, "Предыдущее действие ещё ожидает обработки.", reply_markup=markup)
            return
    else:
        path = entry["status"].with_name("control_request.json")
        if path.exists():
            await show_screen(update, "Предыдущее действие ещё ожидает обработки.", reply_markup=markup)
            return
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(job, ensure_ascii=False))
            tmp.replace(path)
        except OSError:
            await show_screen(update, "Не удалось записать запрос движку.", reply_markup=markup)
            return
    body = "Действие поставлено в очередь. Результат — в логах или разделе управления."
    if snapshot is not None:
        body += "\n\nПоследние полученные данные:\n" + str(snapshot)[:1800]
    await show_screen(update, body, reply_markup=markup)


async def receive_control(update, context, value):
    data = context.user_data
    number, action = data.get("control_number"), data.get("control_action")
    entry = selected_bot(context, [number]) if isinstance(number, str) else None
    if entry is None or data.get("control_batch") != context.bot_data.get("batch"):
        data.clear()
        await show_screen(update, "Выбор устарел.", reply_markup=menu())
        return
    dialog = data.get("control_dialog")
    try:
        if action == "walk":
            parts = value.replace(",", " ").split()
            if len(parts) != 3:
                raise ValueError()
            value = [float(part) for part in parts]
            if not all(math.isfinite(part) for part in value):
                raise ValueError()
        elif action == "chat":
            if value.startswith(">"):
                value = value[1:].strip()
            if not value or len(value.encode("utf-8")) > 240:
                raise ValueError()
        elif action == "dialog":
            if value.casefold() == "закрыть":
                value = -1
            elif re.fullmatch(r"[1-9][0-9]{0,3}", value):
                value = int(value) - 1
            else:
                raise ValueError()
        elif action == "buttons":
            match = re.fullmatch(r"(npc|textdraw)\s+([0-9]{1,9})", value, re.IGNORECASE)
            if not match:
                raise ValueError()
            action, value = match[1].lower(), int(match[2])
        else:
            raise ValueError()
    except ValueError:
        await show_screen(update, "Некорректный ввод. Повторите или вернитесь в меню.")
        return
    data.clear()
    await queue_control(update, context, entry, number, action, value, dialog)


async def show_control(update, context, number, action):
    entry = selected_bot(context, [number])
    if entry is None:
        await show_screen(update, "Бот не найден.", reply_markup=menu())
        return
    prefix = f"{context.bot_data['batch']}:{number}"
    markup = control_keyboard(prefix)
    title = f"Бот #{number} — {entry['nick']}"
    if context.user_data.get("step") == "control_input":
        context.user_data.clear()
    details = read_status(entry)
    result = details.get("control_result")
    character = details.get("character") or {}
    if action == "control":
        await show_screen(update, title + "\nВыберите действие:" + (f"\nПоследний результат: {result}" if result else ""), reply_markup=markup)
        return
    if action in ("halt", "players", "inventory"):
        snapshot = details.get("inventory" if action == "inventory" else "players_view") if action != "halt" else None
        await queue_control(update, context, entry, number, action, snapshot=snapshot)
        return
    if action in ("coords", "character"):
        if action == "coords":
            values = {"Позиция движка": character.get("position"), "Позиция от сервера": details.get("position"),
                      "Цель движения": character.get("target"), "Контрольная точка (x,y,z,радиус)": details.get("checkpoint"),
                      "Race checkpoint": details.get("race_checkpoint"),
                      "Метки карты": details.get("map_icons"),
                      "Ближайшие 3D-надписи": details.get("nearby_labels"),
                      "Проверка pickup (ok/error, всего, до 25 м)": details.get("pickup_scan"),
                      "Ближайшие pickup (до 25 м)": details.get("nearby_pickups"),
                      "Режим синхронизации": character.get("sync"),
                      "Управление заблокировано": details.get("frozen"),
                      "Этап Дяди Славы": details.get("tutorial_stage"),
                      "Маршрут": progress_text(details.get("route_progress"))}
        else:
            cbt2_info = details.get("cbt2_setup")
            values = {"ID": character.get("id"), "Уровень": character.get("level"),
                      "Здоровье": character.get("health"),
                      "Броня": character.get("armour"), "Баланс": character.get("money"),
                      "Скин": character.get("skin"), "Интерьер": character.get("interior"),
                      "Состояние": character.get("sync"), "Управление заблокировано": details.get("frozen")}
            if isinstance(cbt2_info, dict) and cbt2_info.get("enabled"):
                values["Автопрокачка CBT2"] = cbt2_info.get("summary")
        body = "\n".join(f"{key}: {value if value is not None else 'нет данных'}" for key, value in values.items())
        await show_long_screen(update, title, body, markup)
        return
    if action in ("chat", "walk", "dialog", "buttons"):
        if entry["process"].poll() is not None:
            await show_screen(update, "Процесс не работает.", reply_markup=markup)
            return
        dialog = character.get("dialog") if action == "dialog" else None
        if action == "dialog":
            if not dialog or dialog.get("dialog_id") in (None, -1, 65535):
                await show_screen(update, "Движок не видит открытого диалога.", reply_markup=markup)
                return
            prompt = (f"{dialog.get('dialog_title', '')}\n{dialog.get('dialog_info', '')}\n"
                      f"Кнопки: {dialog.get('dialog_button1', '')} / {dialog.get('dialog_button2', '')}\n"
                      "Введите номер строки с 1 (для простого диалога — 1), или «закрыть».")
        elif action == "chat":
            prompt = "Введите сообщение. Для игровой команды поставьте > перед ней, например > /help. Команды Telegram без > не передаются в игру."
        elif action == "walk":
            prompt = "Введите X Y Z через пробел, например 2742.06 -2445.18 21.81."
        else:
            offered = details.get("screen_buttons") or []
            prompt = "\n".join(map(str, offered))[:2200] + "\nДля выбора введите NPC ID или TextDraw ID (например NPC 12). Поддерживаются только эти два типа."
        context.user_data.clear()
        context.user_data.update(step="control_input", control_number=number,
                                 control_batch=context.bot_data["batch"], control_action=action,
                                 control_dialog=dialog)
        await show_screen(update, title + "\n" + prompt[:2700], reply_markup=markup)
        return
    key, heading = {
        "text": ("screen_text", "Последний полученный текст (включая историю)"),
        "buttons": ("screen_buttons", "Последние распознанные кнопки (актуальность не гарантирована)"),
        "interfaces": ("interface_events", "Последние входящие интерфейсы (UTC, известные события и структура неизвестных)"),
    }[action]
    values = details.get(key)
    if action == "interfaces" and isinstance(values, list):
        unknown = details.get("interaction_events") or []
        values = [
            f"{event['time']} UTC | ID {event['id']} | {event['name']}\n{event['json']}"
            for event in values
        ]
        values.append("Неизвестные интерфейсы при первом задании:\n" + ("\n\n".join(
            f"{event['time']} UTC | ID {event['id']}\n{event['json']}" for event in unknown
        ) if unknown else "не обнаружены"))
        rpc = details.get("unknown_rpcs")
        if rpc is not None:
            values.append("Нераспознанные входящие RPC (ID, размер, количество, последнее время UTC):\n" + ("\n".join(
                f"{item['id']} | {item['bytes']} байт | {item['count']} | {item['last']}" for item in rpc
            ) if rpc else "не обнаружены"))
    if values is None:
        body = "Данные пока не получены. Перезапустите игровой процесс после обновления."
    elif not values:
        body = "Движок пока не получил соответствующих элементов."
    else:
        body = "\n\n".join(str(value) for value in values)
    await show_long_screen(update, title + "\n" + heading, body, markup)


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not allowed(update) or update.effective_chat is None or update.effective_chat.type != "private":
        await query.answer("Нет доступа.")
        return
    action = query.data
    if not isinstance(action, str):
        await query.answer("Кнопка устарела. Отправьте /start.", show_alert=True)
        return
    logging.getLogger(__name__).info("Telegram callback received")
    if action.startswith("count:") and context.user_data.get("step") != "count":
        await query.answer("Выбор устарел. Откройте /start.", show_alert=True)
        return
    if action == "saved" and context.user_data.get("step") != "password":
        await query.answer("Кнопка устарела. Откройте /start.", show_alert=True)
        return

    try:
        await query.answer()
    except TelegramError:
        logging.getLogger(__name__).warning("Could not acknowledge Telegram callback")
    if not action.startswith("dodge:"):
        dodge_state = context.bot_data.get("dodge_runner")
        if isinstance(dodge_state, dict):
            dodge_state["status_message"] = None
    context.args = []
    if action == "menu":
        await start(update, context)
    elif action == "dodge:menu":
        await show_dodge_menu(update, context)
    elif action == "dodge:start":
        await start_dodge_runner(update, context)
    elif action == "dodge:stop":
        await stop_dodge_runner(context.bot_data)
        await show_dodge_menu(update, context)
    elif action == "dodge:json":
        await send_dodge_winners_json(update, context)
    elif action == "test:slava":
        await begin_slava_test(update, context)
    elif action == "test:cbt2_upgrade":
        await begin_cbt2_upgrade_test(update, context)
    elif action == "test:cbt2_transfer":
        await begin_cbt2_transfer_test(update, context)
    elif action == "test:cbt2_transfer:start":
        await start_cbt2_transfer_test(update, context)
    elif action == "test:cbt2_upgrade:default":
        ip, port = CBT2_PARALLEL_AUTO_ENDPOINT
        await start_cbt2_upgrade_test(update, context, ip, port)
    elif action == "test:cbt2_upgrade:custom":
        if running(context):
            await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
            return
        context.user_data.clear()
        context.user_data["step"] = "cbt2_test_endpoint"
        await show_screen(
            update,
            "💎 Тест автопрокачки CBT2\n\nВведите IP:порт сервера для теста (например, 80.66.82.19:7030):",
            reply_markup=keyboard([[("↩ К тестам", "section:tests")]]),
        )
    elif action in ("section:accounts", "section:tests"):
        await show_section(update, context, action.split(":")[1])
    elif action in ("mode:existing", "mode:auto", "mode:slava", "mode:slava_reg", "mode:hacking"):
        await begin_mode(update, context, action.split(":")[1])
    elif action == "hacking:start":
        data = context.user_data
        if (data.get("mode") == "hacking" and data.get("step") == "hacking_nicks"
                and data.get("nicks")):
            await launch_hacking(update, context, list(data["nicks"]))
        else:
            await query.answer("Список ников устарел. Откройте /start.", show_alert=True)
    elif action.startswith("count:"):
        await set_count(update, context, action.split(":", 1)[1])

    elif action == "saved":
        data = context.user_data
        if data.get("step") == "password" and rakbot.profile_path(data["ip"], data["port"], data["pending_nick"]).is_file():
            await accept_password(update, context, None)
    elif action in ("settings", "settings:proxy", "settings:auto_upgrade"):
        await show_settings(
            update,
            context,
            toggle=(action == "settings:proxy"),

            auto_upgrade_toggle=(action == "settings:auto_upgrade"),
        )
    elif action == "settings:version":
        context.user_data.clear()
        context.user_data["step"] = "version"
        current = brversion.override_value()
        await show_screen(update, "🧩 Версия клиента для ЗБТ / тестовых серверов.\n\n"
                                  "По умолчанию используется сборка из brvercheck cbt2 "
                                  f"(резерв: {brversion.CBT2_CLIENT_VERSION}, Android platform=1).\n\n"
                                  "Сейчас: " + (f"вручную: {current}" if current else f"авто (brvercheck cbt2 / {brversion.CBT2_CLIENT_VERSION})")
                          + f"\n\nВведите числовой код версии (например, {brversion.CBT2_CLIENT_VERSION}) — или «auto», "
                            "чтобы брать значение автоматически:",
                          reply_markup=keyboard([[("↩ Назад", "settings")]]))
    elif action == "settings:proxy_free":
        context.user_data.clear()
        if context.bot_data.get("proxy_free_running"):
            await show_screen(update, "Проверка уже выполняется.", reply_markup=keyboard([[("↩ Настройки", "settings")]]))
            return
        context.user_data["step"] = "proxy_count"
        await show_screen(update,
                          "🆓 Сколько рабочих прокси найти?\n\n"
                          "Введи числом от 1 до 200 — проверю кандидатов из открытых списков, "
                          "пока не найду столько прокси с рабочим UDP. Пинг каждого прошедшего "
                          "покажу, но на выбор он не влияет: берётся каждый, кто прошёл UDP:",
                          reply_markup=keyboard([
                              [("25", "settings:proxy_free:25"), ("50", "settings:proxy_free:50")],
                              [("100", "settings:proxy_free:100"), ("200", "settings:proxy_free:200")],
                              [("↩ Настройки", "settings")],
                          ]))
    elif re.fullmatch(r"settings:proxy_free:[0-9]{1,3}", action):
        await start_proxy_refresh(update, context, int(action.rsplit(":", 1)[1]))
    elif action == "settings:proxy_check":
        context.user_data.clear()
        if context.bot_data.get("proxy_free_running"):
            await show_screen(update, "Проверка уже выполняется.", reply_markup=keyboard([[("↩ Настройки", "settings")]]))
            return
        pool = proxy_pool()
        if not pool:
            await show_screen(update, "Пул пуст — сначала нажми «🆓 Найти прокси».",
                              reply_markup=keyboard([[("↩ Настройки", "settings")]]))
            return
        context.bot_data["proxy_free_running"] = True
        progress = await update.effective_chat.send_message(
            f"🔍 Проверка пула ({len(pool)})\n\nПроверяю UDP-ASSOCIATE и меряю пинг…")
        asyncio.create_task(recheck_pool(context.bot_data, progress))
    elif action == "settings:proxy_clear":
        context.user_data.clear()
        try:
            save_settings(proxy_pool=[], proxy_pings={})
        except OSError:
            await show_screen(update, "Не удалось очистить пул.",
                              reply_markup=keyboard([[("↩ Настройки", "settings")]]))
            return
        await show_screen(update, "🗑 Пул очищен.", reply_markup=keyboard([[("↩ Настройки", "settings")]]))
    elif action.startswith("settings:cap:"):
        delta = {"-1": -1, "0": 0, "1": 1}.get(action.rsplit(":", 1)[1], 0)
        await show_settings(update, context, cap_delta=delta)
    elif action in ("settings:texts", "settings:text_list", "settings:text_interval", "settings:text_stop", "settings:text_auto"):
        await show_message_settings(update, context, action)
    elif action == "resources":
        await show_screen(update, "Ресурсы хостинга\n\n" + resource_summary(context.bot_data) + memory_summary(context.bot_data), reply_markup=menu())
    elif action == "promo":
        await begin_mode(update, context, "promo")
    elif action == "unlimited":
        await begin_mode(update, context, "unlimited")
    elif action == "manage":
        await show_manage(update, context)
    elif action in ("manage:follow", "manage:repeat"):
        context.user_data.clear()
        context.user_data["step"] = "manage_follow" if action == "manage:follow" else "manage_repeat"
        if action == "manage:follow":
            prompt = ("🚶 Идти за персонажем\n\nПришли ник персонажа, за которым должны идти все боты "
                      "(начнут идти, когда он подойдёт на 10 м). Пришли «Стоп», чтобы выключить.")
        else:
            prompt = ("🔁 Повтор текста\n\nПришли ник своего персонажа — все боты моментально повторят "
                      "каждое его сообщение в чате. Пришли «Стоп», чтобы выключить.")
        await show_screen(update, prompt, reply_markup=manage_keyboard())
    elif action == "manage:spawn" or re.fullmatch(r"manage:spawn:[0-9]{1,2}", action):
        context.user_data.clear()
        context.user_data["step"] = "manage_spawn"
        suffix = action.rsplit(":", 1)[-1]
        if suffix.isdigit() and int(suffix) < len(stations.STATION_NAMES):
            await receive_manage(update, context, stations.STATION_NAMES[int(suffix)])
            return
        await show_screen(update,
                          "🚉 Спавн\n\nВыбери вокзал кнопкой или пришли его название текстом. "
                          "Каждый бот будет перезаходить в игру, пока не окажется в 500 м от "
                          "выбранного вокзала. Пришли «Стоп», чтобы выключить.",
                          reply_markup=spawn_keyboard())
    elif action == "status":
        await status_command(update, context)
    elif re.fullmatch(r"status:page:[0-9]{1,9}", action):
        await status_command(update, context, page=int(action.rsplit(":", 1)[1]))
    elif action == "stop":
        await stop_command(update, context)
    elif action.startswith("b:"):
        parts = action.split(":")
        if len(parts) not in (4, 5) or parts[1] != context.bot_data.get("batch"):
            await show_screen(update, "Эти кнопки устарели. Откройте статус заново.", reply_markup=menu())
            return
        context.args = [parts[2]]
        handler = {"status": status_command, "logs": logs_command, "stop": stop_command}.get(parts[3])
        if parts[3] in ("control", "text", "buttons", "interfaces", "chat", "walk", "halt", "coords", "character", "players", "inventory", "dialog") and len(parts) == 4:
            await show_control(update, context, parts[2], parts[3])
        elif parts[3] == "tutorial" and len(parts) == 4:
            entry = selected_bot(context, context.args)
            if entry is None:
                await show_screen(update, "Бот не найден.", reply_markup=menu())
                return
            current = read_status(entry)
            trace = current.get("tutorial_trace") or []
            body = "\n".join(str(line) for line in trace) or "Этапы пока не получены."
            if current.get("story_progress"):
                info = {"nick": entry["nick"], "online": world_evidence(current),
                        "stop": entry.get("stop_requested")}
                body = format_story_log(parts[2], info, current, entry["process"].poll() is None)
            title = "📋 Дядя Слава — этапы"
            if progress := progress_text(current.get("route_progress")):
                title += "\n" + progress
            await show_long_screen(update, title, body, bot_keyboard(context, int(parts[2]), entry))
        elif parts[3] in ("tutorial_pause", "tutorial_resume", "tutorial_pickup", "tutorial_interact") and len(parts) == 4:
            entry = selected_bot(context, context.args)
            if entry is None or not entry.get("tutorial_enabled") or not read_status(entry).get("story_source"):
                await show_screen(update, "Сюжетные команды недоступны.", reply_markup=menu())
                return
            await queue_control(update, context, entry, parts[2], parts[3])
        elif parts[3] == "cbt2_logs" and len(parts) == 4:
            entry = selected_bot(context, context.args)
            if entry is None:
                await show_screen(update, "Бот не найден.", reply_markup=menu())
                return
            cbt2_info = read_status(entry).get("cbt2_setup")
            body = format_cbt2_upgrade_log(cbt2_info)
            await show_long_screen(
                update,
                f"💎 Автопрокачка CBT2 — #{parts[2]} {entry['nick']}",
                body,
                bot_keyboard(context, int(parts[2]), entry),
            )
        elif parts[3] == "autotext" and len(parts) == 4:
            await toggle_messages(update, context, parts[2])
        elif handler and len(parts) == 4:
            await handler(update, context)
        elif parts[3] == "spawn" and len(parts) == 5:
            context.args.append(parts[4])
            await spawn_command(update, context)


async def error_handler(update, context):
    # Do not log raw updates or exception messages: they may contain passwords or tokens.
    logging.getLogger(__name__).error("Telegram handler failed: %s", type(context.error).__name__)
    if isinstance(update, Update) and update.callback_query and update.effective_chat and allowed(update):
        try:
            await update.effective_chat.send_message("Не удалось выполнить действие. Откройте /start и попробуйте снова.")
        except TelegramError:
            pass


async def shutdown(app):
    stop_messages(app.bot_data)
    await cancel_launch(app.bot_data)
    await stop_dodge_runner(app.bot_data)
    await stop_all_processes(list(app.bot_data.get("bots", {}).values()))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    int(os.environ["BOT_OWNER_ID"])
    max_bots()
    app = (
        Application.builder()
        .token(os.environ["BOT_TOKEN"])
        .concurrent_updates(True)
        .connection_pool_size(16)
        .get_updates_connection_pool_size(4)
        .post_stop(shutdown)
        .build()
    )
    app.add_handler(CommandHandler("setchannel", setchannel_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("setadmin", setadmin_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("status", status_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("stop", stop_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("logs", logs_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("mapexport", mapexport_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("spawn", spawn_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(button_callback))

    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT, receive_text))
    app.add_error_handler(error_handler)
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
