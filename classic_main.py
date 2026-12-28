import asyncio
from functools import partial
from html import escape
import json
import logging
import math
import time
import os
import re
import secrets
from ipaddress import IPv4Address
from subprocess import TimeoutExpired
from urllib.parse import urlsplit

from telegram import InputFile, Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo, MenuButtonWebApp
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import classic_rakbot as rakbot
from launch_plan import PAIR_COUNT, PAIR_TOTAL, LaunchTarget, pair_preview, read_account, saved_pairs, saved_target
from miniapp_cards import bot_card, world_evidence
from miniapp_http import PanelError, panel_url, serve
from miniapp_launch import parse_launch, server_address, valid_nick
from slava_auto import (MAX_ATTEMPTS, RANDOM_BOTS_PER_SERVER, RANDOM_SERVER_COUNT,
                        RANDOM_TOTAL, fetch_servers, random_password, random_servers)
from story_log import format_story_log
from classic_resources import MIB, memory_budget, launch_headroom
from proxy_check import local_test, configured_test


LAUNCH_INTERVAL = 10


def allowed(update):
    return update.effective_user.id == int(os.environ["BOT_OWNER_ID"])


def max_bots():
    limit = int(os.environ.get("BOT_MAX", "1"))
    if limit < 1:
        raise ValueError("BOT_MAX must be a positive integer")
    return limit


def mode_limit(mode):
    if mode == "slava_v3":
        return min(RANDOM_TOTAL, max_bots()) if "BOT_MAX" in os.environ else RANDOM_TOTAL
    if mode in ("slava", "slava_pairs"):
        limit = PAIR_TOTAL if mode == "slava_pairs" else 5
        return min(limit, max_bots()) if "BOT_MAX" in os.environ else limit
    return max_bots()


def bots(context):
    return context.bot_data.setdefault("bots", {})


def batch_running(shared):
    task = shared.get("launch_task")
    return (task is not None and not task.done()) or any(
        item["process"].poll() is None for item in shared.get("bots", {}).values()
    )


def batch_lock(shared):
    # Telegram and the web handlers share this loop, including while awaiting I/O.
    return shared.setdefault("batch_lock", asyncio.Lock())


def process_rss_kib(pid):
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as file:
            for line in file:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def resource_snapshot(data):
    budget = memory_budget()
    if budget is None:
        return None
    samples = [process_rss_kib(entry["process"].pid)
               for entry in data.get("bots", {}).values() if entry["process"].poll() is None]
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
            f"Расчёт на новый процесс: {per_client / MIB:.1f} МиБ\n"
            f"Дополнительных процессов по RAM: примерно {slots} (без учёта CPU и BOT_MAX)")


def memory_summary(data):
    pids = [os.getpid()] + [entry["process"].pid for entry in data.get("bots", {}).values()
                            if entry["process"].poll() is None]
    readings = [process_rss_kib(pid) for pid in pids]
    available = [value for value in readings if value is not None]
    if not available:
        return ""
    return (f"\nRAM процессов (RSS): {sum(available) / 1024:.1f} МиБ"
            f" ({len(available)}/{len(pids)} измерено; общая память может учитываться повторно)")


def batch_summary(data):
    entries = data.get("bots", {})
    total = data.get("batch_total", len(entries))
    attempted = data.get("batch_attempted", len(entries))
    active = [entry for entry in entries.values() if entry["process"].poll() is None]
    snapshots = [read_state_info(entry) for entry in active]
    states = [item.get("state", "connecting") for item in snapshots]
    connected = sum(state in ("idle", "registering", "logging_in", "authenticated", "submitted",
                              "registration_pending") for state in states)
    in_world = sum(world_evidence(item) for item in snapshots)
    pending = sum(item.get("state") in ("submitted", "registration_pending")
                  and not world_evidence(item) for item in snapshots)
    plan = (f"План — {PAIR_COUNT} серверов по 2 бота\n" if data.get("paired") else
            f"План — по {RANDOM_BOTS_PER_SERVER} бота на {RANDOM_SERVER_COUNT} случайных серверах\n"
            if data.get("random_servers") else "")
    remaining = max(0, total - attempted)
    queue = f"В очереди: {remaining}"
    if remaining and data.get("stop_launch"):
        queue = f"В очереди: 0\nБез запуска: {remaining}"
    return (
        f"{plan}Запущено процессов: {len(active)}/{total}\n"
        f"Соединение установлено: {connected}\n"
        f"🟢 В игре (получены игровые данные): {in_world}\n"
        f"Вход подтверждён протоколом: {states.count('authenticated')}\n"
        f"Регистрация отправлена, ждём игровые данные: {pending}\n"
        f"Ожидают соединения: {states.count('connecting')}\n"
        f"{queue}\n"
        f"Не работают: {max(0, attempted - len(active))}"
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


def load_settings():
    try:
        data = json.loads((rakbot.DATA / "settings.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(**changes):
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


def proxy_enabled():
    return load_settings().get("proxy") is True


def save_proxy(enabled):
    save_settings(proxy=enabled)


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
        path = entry["status"].with_name("control_request.json")
        try:
            if json.loads(path.read_text()).get("action") == "scheduled_chat":
                path.unlink(missing_ok=True)
        except (OSError, ValueError, AttributeError):
            pass


def message_options():
    data = load_settings()
    texts = data.get("message_texts", [])
    interval = data.get("message_interval", 60)
    if not isinstance(texts, list) or not all(isinstance(t, str) and t.strip() and not t.lstrip().startswith("/") and len(t.encode("utf-8")) <= 240 for t in texts):
        texts = []
    if type(interval) is not int or not 60 <= interval <= 86400:
        interval = 60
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
        if enabled and not os.environ.get("BOT_AUTOTEXT_TEST_ENDPOINT"):
            await show_screen(update, "Укажите разрешённый тестовый сервер в BOT_AUTOTEXT_TEST_ENDPOINT (IP:порт).",
                              reply_markup=message_settings_keyboard())
            return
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
        body = "Пришлите тексты одним сообщением, каждый с новой строки (до 20, до 240 байт каждый). «Очистить» удалит список. Только обычные сообщения, не команды."
    elif action == "settings:text_interval":
        context.user_data["step"] = "message_interval"
        body = "Введите интервал в секундах от 60 до 86400."
    else:
        active = context.bot_data.get("message_bot") if message_running(context.bot_data) else None
        active_text = "автоочередь" if active == "auto" else active if active is not None else "нет"
        auto = "ВКЛ" if auto_messages_enabled() else "ВЫКЛ"
        body = f"📝 Тексты для автосообщений\nИнтервал: {interval} сек.\nАвтозапуск: {auto}\nАктивный бот: {active_text}\n\n"
        body += ("\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))[:2500] if texts else "Список пуст.")
        body += ("\n\nАвтозапуск применяется к следующей авторегистрации на указанном тестовом сервере."
                 "\nОдин общий интервал для всех аккаунтов. Ручной запуск: Статус → нужный бот → Автотекст."
                 "\nТолько на сервере, где разрешены автоматические сообщения.")
    await show_screen(update, body, reply_markup=message_settings_keyboard())


async def receive_message_settings(update, context, value):
    step = context.user_data.get("step")
    if step == "message_texts":
        texts = [] if value.casefold() == "очистить" else list(dict.fromkeys(t.strip() for t in value.splitlines() if t.strip()))
        if len(texts) > 20 or any(t.startswith("/") or len(t.encode("utf-8")) > 240 for t in texts):
            await show_screen(update, "До 20 обычных текстов, каждый до 240 байт. Повторите.")
            return
        changes = {"message_texts": texts}
    else:
        if not re.fullmatch(r"[0-9]{2,5}", value) or not 60 <= int(value) <= 86400:
            await show_screen(update, "Введите от 60 до 86400 секунд.")
            return
        changes = {"message_interval": int(value)}
    try:
        save_settings(**changes)
    except OSError:
        await show_screen(update, "Не удалось сохранить настройки.")
        return
    stop_messages(context.bot_data)
    await show_message_settings(update, context, "settings:texts")


def autotext_ready(entry):
    if entry["process"].poll() is not None:
        return False
    state = read_state_info(entry)
    return state.get("state") == "authenticated" or world_evidence(state)


def queue_scheduled_message(entry, texts):
    path = entry["status"].with_name("control_request.json")
    if path.exists():
        return False
    job = {"action": "scheduled_chat", "value": secrets.choice(texts), "time": time.time()}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False))
    tmp.replace(path)
    return True


async def periodic_messages(shared, entry, texts, interval):
    try:
        while entry["process"].poll() is None:
            await asyncio.sleep(interval)
            if not autotext_ready(entry):
                return
            queue_scheduled_message(entry, texts)
    except OSError:
        logging.getLogger(__name__).warning("Autotext stopped: request write failed")


async def periodic_auto_messages(shared, texts, interval, endpoint):
    last = 0
    try:
        while True:
            await asyncio.sleep(interval)
            entries = shared.get("bots", {})
            launch = shared.get("launch_task")
            if (launch is None or launch.done()) and not any(
                    entry["process"].poll() is None for entry in entries.values()):
                return
            ready = sorted(number for number, entry in entries.items()
                           if entry.get("endpoint") == endpoint and entry["process"].poll() is None
                           and world_evidence(read_state_info(entry)))
            for number in [n for n in ready if n > last] + [n for n in ready if n <= last]:
                if queue_scheduled_message(entries[number], texts):
                    last = number
                    break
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
            message = f"Автотекст включён. Первое сообщение через {interval} сек. Остановить можно здесь или в настройках."
    await show_screen(update, message, reply_markup=bot_keyboard(context, int(number), entry))


def normalize_proxy(value):
    if not value.lower().startswith("socks5://"):
        value = "socks5://" + value
    parsed = urlsplit(value)
    ip = IPv4Address(parsed.hostname or "")
    if (not ip.is_global or ip.is_multicast or not parsed.port
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("Invalid public SOCKS5 address")
    return value


def proxy_address():
    value = load_settings().get("proxy_address")
    if not isinstance(value, str) or not value:
        return None
    try:
        return normalize_proxy(value)
    except ValueError:
        return None


def proxy_configured():
    return proxy_address() is not None


async def receive_proxy(update, context, value):
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass
    try:
        address = None if value.casefold() == "очистить" else normalize_proxy(value)
    except ValueError:
        await update.effective_chat.send_message("Введите публичный IPv4 и порт SOCKS5 либо «Очистить».")
        return
    try:
        save_settings(proxy=False, proxy_address=address)
    except OSError:
        await update.effective_chat.send_message("Не удалось сохранить прокси.")
        return
    context.user_data.clear()
    await update.effective_chat.send_message(
        "Адрес сохранён. Проверьте прокси и включите его вручную." if address else "Адрес удалён. Прокси выключен.",
        reply_markup=keyboard([[("↩ Настройки", "settings")]]),
    )


async def show_settings(update, context, toggle=False, tutorial_toggle=False):
    context.user_data.clear()
    enabled = proxy_enabled()
    message = "⚙️ Настройки"
    tutorial = load_settings().get("tutorial") is True
    if tutorial_toggle:
        try:
            save_settings(tutorial=not tutorial)
            tutorial = not tutorial
        except OSError:
            message += "\nНе удалось сохранить настройки."
    if toggle:
        if not enabled and not proxy_configured():
            message += "\nСначала укажите доверенный SOCKS5-прокси в настройках."
        else:
            try:
                save_proxy(not enabled)
                enabled = not enabled
            except OSError:
                message += "\nНе удалось сохранить настройки."
    message += "\nПрокси: " + ("включён" if enabled else "выключен")
    if enabled and not proxy_configured():
        message += "\nАдрес прокси отсутствует или имеет неверный формат."
    message += "\nАдрес: " + ("сохранён" if proxy_configured() else "не задан")
    message += "\nВ режиме «Авто» " + ("включён сюжет" if tutorial else "включён пропуск обучения")
    message += "\nКнопка «Дядя Слава» в главном меню всегда запускает сюжет."
    message += "\nИзменение применяется к следующему запуску, текущие подключения не меняются."
    markup = keyboard([
        [("Прокси: " + ("🟢 ВКЛ" if enabled else "⚪ ВЫКЛ"), "settings:proxy")],
        [("✏️ Адрес прокси", "settings:proxy_address")],
        [("🔍 Проверить прокси", "settings:proxy_check")],
        [("🧪 Тестовый прокси", "settings:proxy_local")],
        [("Сюжет в «Авто» · " + ("🟢 ВКЛ" if tutorial else "⚪ ВЫКЛ"), "settings:tutorial")],
        [("📝 Тексты", "settings:texts")],
        [("↩ Назад", "menu")],
    ])
    await show_screen(update, message, reply_markup=markup)


def menu():
    markup = keyboard([
        [("Дядя Слава", "mode:slava")],
        [("Дядя Слава 2", "mode:slava_v2")],
        [("Дядя Слава 3", "mode:slava_v3")],
        [("Дядя Слава · вручную", "mode:slava_manual")],
        [("👤 Существующий аккаунт", "mode:existing")],
        [("🤖 Авто", "mode:auto")],
        [("📊 Статус", "status"), ("⏹ Остановить всех", "stop")],
        [("📈 Ресурсы хостинга", "resources"), ("⚙️ Настройки", "settings")],
    ])
    url = panel_url()
    if url:
        button = InlineKeyboardButton("Открыть RakBot", web_app=WebAppInfo(url))
        return InlineKeyboardMarkup([[button], *markup.inline_keyboard])
    return markup


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update) or update.effective_chat is None or update.effective_chat.type != "private":
        return
    context.user_data.clear()
    await show_screen(update, "🤖 RakBot\n\nДядя Слава — новый персонаж и автоматический выбор сервера\n"
                      "Дядя Слава 2 — новый аккаунт или 10×2 для сохранённых персонажей\n"
                      "Дядя Слава 3 — пятьдесят новых персонажей на случайных серверах\n"
                      "👤 Существующий аккаунт — вход\n🤖 Авто — новые аккаунты\n📊 Статус — управление и обучение",
                      reply_markup=menu())


async def prepare_pairs(shared):
    if batch_running(shared):
        raise PanelError("Сначала остановите текущую группу.", 409)
    limit = mode_limit("slava_pairs")
    if limit < PAIR_TOTAL:
        raise PanelError(f"Для запуска 10×2 нужно {PAIR_TOTAL} ботов. На хостинге задан BOT_MAX={limit}. "
                         f"Установите BOT_MAX={PAIR_TOTAL} и перезапустите RakBot.")
    return await asyncio.to_thread(saved_pairs)


async def start_pairs(shared, preview, announce=None):
    # Rebuild under batch_lock so a changed profile cannot silently replace a selection.
    targets = await prepare_pairs(shared)
    if preview != pair_preview(targets):
        raise PanelError("Состав группы изменился. Откройте «Дядя Слава 2» заново.", 409)
    await start_batch(shared, targets, "slava_pairs", announce)


async def confirm_pairs(update, context, wizard):
    data = context.user_data
    shared = context.bot_data
    if data.get("step") != "pairs" or data.get("wizard") != wizard:
        await show_screen(update, "Кнопка устарела. Снова выберите «Дядя Слава 2».", reply_markup=menu())
        return
    preview, batch = data["preview"], data["batch"]
    data.clear()

    async def announce():
        await show_screen(update, "Дядя Слава 2 · запускаю 20 ботов по очереди. "
                          "Проверить подключения можно в разделе «Статус».", reply_markup=menu())
        return await update.effective_chat.send_message("Дядя Слава 2 · подготовка запуска 10×2")

    try:
        async with batch_lock(shared):
            if shared.get("batch") != batch:
                raise PanelError("Группа изменилась. Откройте «Дядя Слава 2» заново.", 409)
            await start_pairs(shared, preview, announce)
    except PanelError as exc:
        await show_screen(update, str(exc), reply_markup=menu())


async def begin_mode(update, context, mode):
    if batch_running(context.bot_data):
        await show_screen(update, "Сначала остановите запущенные RakBot.", reply_markup=menu())
        return
    context.user_data.clear()
    if mode == "slava_v2":
        await show_screen(
            update,
            "Дядя Слава 2\n\n«Новый аккаунт» — сам выберу сервер, ник и пароль для одного персонажа. "
            "Если ник занят, выберу другой. После подтверждения регистрации начну сюжет.\n\n"
            "«10×2» — по два сохранённых персонажа на каждом из десяти серверов.",
            reply_markup=keyboard([[("Новый аккаунт · 1 бот", "mode:slava_new")],
                                   [("10×2 · сохранённые аккаунты", "mode:slava_pairs")],
                                   [("↩ Назад", "menu")]]))
        return
    if mode == "slava_v3":
        await show_screen(update, "Дядя Слава 3 · выбираю случайные серверы…")

        async def announce():
            await show_screen(update, "Дядя Слава 3 · запускаю 50 ботов: по 5 на каждом случайном сервере. "
                              "У каждого бота свой ник и пароль из 6 цифр. "
                              "Пароль будет в карточке персонажа после подтверждения регистрации, "
                              "а account.json придёт в этот чат после выхода каждого бота.",
                              reply_markup=menu())
            return await update.effective_chat.send_message("Дядя Слава 3 · подготовка запуска 50 ботов")

        try:
            async with batch_lock(context.bot_data):
                await start_quick_slava_v3(context.bot_data, announce)
        except PanelError as exc:
            await show_screen(update, str(exc), reply_markup=menu())
        return
    if mode in ("slava", "slava_new"):
        title = "Дядя Слава 2" if mode == "slava_new" else "Дядя Слава"
        await show_screen(update, f"{title} · ищу сервер со свободными местами…")

        async def announce():
            await show_screen(update, f"{title} · создаю персонажа. После подтверждения регистрации пароль будет "
                              "в карточке персонажа. После выхода пришлю account.json в этот чат.",
                              reply_markup=menu())
            return await update.effective_chat.send_message(f"{title} · подготовка подключения")

        try:
            async with batch_lock(context.bot_data):
                await start_quick_slava(context.bot_data, announce)
        except PanelError as exc:
            await show_screen(update, str(exc), reply_markup=menu())
        return
    if mode == "slava_pairs":
        try:
            async with batch_lock(context.bot_data):
                preview = pair_preview(await prepare_pairs(context.bot_data))
                wizard = secrets.token_hex(4)
                context.user_data.update(step="pairs", wizard=wizard, preview=preview,
                                         batch=context.bot_data.get("batch"))
        except PanelError as exc:
            await show_screen(update, str(exc), reply_markup=menu())
            return
        lines = [f"{i}. {item['endpoint']}\n   {' · '.join(item['nicks'])}"
                 for i, item in enumerate(preview, 1)]
        await show_screen(update, "Дядя Слава 2 · 10 серверов по 2 бота\n\n" + "\n".join(lines)
                          + "\n\nЗапуск по очереди с паузой 10 секунд. Проверьте адреса и ники.",
                          reply_markup=keyboard([[("Запустить 20 ботов", f"pairs-start:{wizard}")],
                                                 [("↩ Отмена", "menu")]]))
        return
    if mode == "slava_manual":
        context.user_data.update(step="ip", mode="slava", accounts=[], wizard=secrets.token_hex(4))
        await show_screen(update, "Дядя Слава · 1 из 3\nВведите IP:порт сервера. Можно отправить IP и порт отдельно.",
                          reply_markup=keyboard([[("↩ Отмена", "menu")]]))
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


async def next_slava_account(update, context):
    data = context.user_data
    if len(data["accounts"]) == data["count"]:
        await launch_accounts(update, context)
        return
    data["step"] = "nick"
    index = len(data["accounts"]) + 1
    await show_screen(update, f"Дядя Слава · бот {index} из {data['count']}\nВведите отдельный ник в формате Name_Surname.",
                      reply_markup=keyboard([[("↩ Отмена", "menu")]]))


async def set_count(update, context, value):
    data = context.user_data
    limit = mode_limit(data.get("mode"))
    if data.get("step") == "count" and data.get("mode") == "slava":
        if value not in {str(i) for i in range(1, limit + 1)}:
            await show_screen(update, f"Выберите число ботов от 1 до {limit}.")
            return
        data["count"] = int(value)
        await next_slava_account(update, context)
        return
    if data.get("step") != "count" or data.get("mode") != "auto":
        return
    if not value.isascii() or not value.isdecimal() or len(value) > len(str(limit)) or not 1 <= int(value) <= limit:
        await show_screen(update, f"Введите целое число от 1 до {limit}:")
        return
    data.update(count=int(value), accounts=[], step="ip")
    await show_screen(update, "Введите IP-адрес игрового сервера (например, 80.66.82.51):", reply_markup=keyboard([[("↩ Отмена", "menu")]]))


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update) or update.effective_chat is None or update.effective_chat.type != "private":
        return
    value = update.message.text.strip()
    data = context.user_data

    if data.get("step") == "proxy_address":
        await receive_proxy(update, context, value)
    elif data.get("step") in ("message_texts", "message_interval"):
        await receive_message_settings(update, context, value)
    elif data.get("step") == "control_input":
        await receive_control(update, context, value)
    elif data.get("step") == "count":
        await set_count(update, context, value)
    elif data.get("step") == "ip":
        ip_part, separator, port_part = value.partition(":") if data["mode"] == "slava" else (value, "", "")
        try:
            ip = server_address(ip_part.strip())
        except PanelError:
            await show_screen(update, "Введите корректный публичный IPv4-адрес:")
            return
        data["ip"] = str(ip)
        data["step"] = "port"
        if not separator:
            await show_screen(update, "Введите порт игрового сервера (например, 5125):")
            return
        await receive_port(update, context, port_part.strip())
    elif data.get("step") == "port":
        await receive_port(update, context, value)
    elif data.get("step") == "nick":
        if not valid_nick(value):
            await show_screen(update, "Введите ник в формате Name_Surname, до 20 символов:")
            return
        if value.casefold() in {nick.casefold() for nick, _ in data["accounts"]}:
            await show_screen(update, "Этот ник уже выбран. Введите другой ник:")
            return
        data["pending_nick"] = value
        data["step"] = "password"
        rows = [[("↩ Отмена", "menu")]]
        if rakbot.profile_path(data["ip"], data["port"], value).is_file():
            rows.insert(0, [("Использовать сохранённый пароль", "saved")])
        prompt = "Введите игровой пароль."
        if data["mode"] == "slava":
            prompt = f"Введите игровой пароль для {value} или отправьте минус (-) для регистрации нового аккаунта."
        await show_screen(update, prompt + "\nПопробую удалить сообщение после ввода. Пароль сохраняется в профиле на хостинге.",
                          reply_markup=keyboard(rows))
    elif data.get("step") == "password":
        password = update.effective_message.text
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
        if not password.strip() or len(password) > 128:
            await update.effective_chat.send_message("Введите непустой пароль длиной не более 128 символов:")
            return
        await accept_password(update, context, password)
    else:
        await show_screen(update, "Выберите действие:", reply_markup=menu())


async def receive_port(update, context, value):
    data = context.user_data
    if not value.isascii() or not value.isdecimal() or len(value) > 5 or not 1 <= int(value) <= 65535:
        await show_screen(update, "Порт должен быть целым числом от 1 до 65535. Попробуйте ещё раз:")
        return
    data["port"] = int(value)
    if data["mode"] == "auto":
        used = set()
        for _ in range(data["count"]):
            nick = rakbot.random_nick(data["ip"], data["port"], used)
            used.add(nick.casefold())
            data["accounts"].append((nick, None))
        await launch_accounts(update, context)
    else:
        data["step"] = "nick"
        title = "Дядя Слава · 2 из 3\n" if data["mode"] == "slava" else ""
        await show_screen(update, title + "Введите ник аккаунта (Name_Surname).",
                          reply_markup=keyboard([[("↩ Отмена", "menu")]]))


async def accept_password(update, context, password):
    data = context.user_data
    if data["mode"] == "slava" and password is not None and password.strip() == "-":
        password = "-"
    data["accounts"].append((data.pop("pending_nick"), password))
    if data["mode"] != "slava":
        await launch_accounts(update, context)
    elif "count" in data:
        await next_slava_account(update, context)
    else:
        data["step"] = "count"
        buttons = [(str(i), f"slava-count:{data['wizard']}:{i}") for i in range(1, mode_limit("slava") + 1)]
        await show_screen(update, "Дядя Слава · 3 из 3\nСколько ботов запустить, включая первого? Для каждого следующего понадобится свой ник и пароль или минус.",
                          reply_markup=keyboard([buttons, [("↩ Отмена", "menu")]]))


async def launch_accounts(update, context):
    data = context.user_data
    accounts = data.pop("accounts")
    count, ip, port, mode = data["count"], data["ip"], data["port"], data["mode"]
    data.clear()

    async def announce():
        note = ("Дядя Слава · запускаю ботов по очереди\nСтатус → персонаж → ЛОГ покажет текущий этап."
                if mode == "slava" else "🚀 Запуск начат. Следите за отдельным сообщением очереди или откройте статус.")
        await show_screen(update, note, reply_markup=menu())
        return await update.effective_chat.send_message(
            "📡 Статус подключений\n\nПодготовка запуска\n\n" + batch_summary(context.bot_data)
        )

    try:
        async with batch_lock(context.bot_data):
            if count != len(accounts):
                raise PanelError("Проверьте количество персонажей.")
            targets = [LaunchTarget(ip, port, *account) for account in accounts]
            await start_batch(context.bot_data, targets, mode, announce)
    except PanelError as exc:
        await show_screen(update, str(exc), reply_markup=menu())


async def start_quick_slava(shared, announce=None):
    """Single new character, under the same batch lock as a manual launch."""
    if batch_running(shared):
        raise PanelError("Сначала остановите текущую группу.", 409)
    servers = await fetch_servers()
    ip, port = servers[0]
    nick = rakbot.random_nick(ip, port, set())
    await start_batch(shared, [LaunchTarget(ip, port, nick, "-")], "slava", announce, alternatives=servers[1:])


async def start_quick_slava_v3(shared, announce=None):
    """New characters with full story: five bots on each random server.

    A random pool of up to ten available servers is sampled; every server
    in the pool gets RANDOM_BOTS_PER_SERVER bots (50 in total when ten
    servers are available). Each bot registers a new character through the
    same quick gate as a single launch — random locally-free nickname,
    own password of six digits, full Uncle Slava story after the game
    confirms registration. The pool itself is passed as alternatives: a
    bot moves to another pool server only when the game reports a queue
    or no free slots before registration starts.
    """
    if batch_running(shared):
        raise PanelError("Сначала остановите текущую группу.", 409)
    servers = await fetch_servers()
    pool = random_servers(servers, RANDOM_SERVER_COUNT)
    if not pool:
        raise PanelError("Нет доступных серверов со свободными местами. Повторите запуск позже.", 503)
    total = RANDOM_BOTS_PER_SERVER * len(pool)
    limit = mode_limit("slava_v3")
    if limit < total:
        raise PanelError(f"Для запуска {total} ботов (по {RANDOM_BOTS_PER_SERVER} на сервер) "
                         f"нужно BOT_MAX={total}. На хостинге задано BOT_MAX={limit}. "
                         f"Установите {total} и перезапустите RakBot.")
    targets = []
    passwords = set()
    for ip, port in pool:
        used = set()
        for _ in range(RANDOM_BOTS_PER_SERVER):
            nick = rakbot.random_nick(ip, port, used)
            used.add(nick.casefold())
            password = random_password()
            while password in passwords:
                password = random_password()
            passwords.add(password)
            targets.append(LaunchTarget(ip, port, nick, password))
    await start_batch(shared, targets, "slava_v3", announce, alternatives=list(pool))


async def send_account_on_exit(entry, send_document):
    """Only a newly created, confirmed character may produce a private receipt."""
    if not entry.get("new_account") or not entry.get("registering"):
        return
    try:
        while entry["process"].poll() is None:
            await asyncio.sleep(0.5)
        status = read_status(entry)
        if not isinstance(status, dict) or status.get("account_confirmed") is not True:
            return
        account = read_account(entry["status"].with_name("account.json"))
        if (not account or account["nick"] != entry["nick"]
                or f"{account['ip']}:{account['port']}" != entry["endpoint"]):
            entry["account_delivery"] = "invalid"
            return
        payload = json.dumps(account, ensure_ascii=False, indent=2).encode("utf-8")
        await send_document(
            document=InputFile(payload, filename=entry.get("account_file") or "account.json"),
            caption=f"Дядя Слава · {entry['nick']} · {entry['endpoint']}\nВ файле есть пароль. Храните его в тайне.",
        )
        entry["account_delivery"] = "sent"
    except Exception as exc:
        # A failed Telegram request may already have reached the owner. Never resend blindly.
        entry["account_delivery"] = "failed"
        logging.getLogger(__name__).warning("Account delivery failed: %s", type(exc).__name__)


async def finish_account_delivery(shared, number=None):
    deliveries = shared.get("account_deliveries") or {}
    if number is not None:
        task = deliveries.pop(number, None)
        if task is None:
            return
        if shared.get("account_delivery_task") is task:
            shared.pop("account_delivery_task", None)
        await asyncio.shield(task)
        return
    tasks = list(deliveries.values())
    legacy = shared.pop("account_delivery_task", None)
    if legacy is not None and legacy not in tasks:
        tasks.append(legacy)
    deliveries.clear()
    for task in tasks:
        await asyncio.shield(task)


async def start_batch(shared, targets, mode, announce=None, *, alternatives=None):
    """Call under batch_lock, for both chat and Mini App launches."""
    if batch_running(shared) or not 1 <= len(targets) <= mode_limit(mode):
        raise PanelError("Проверьте лимит и остановите текущие процессы.", 409)
    random_batch = alternatives is not None and len(targets) > 1
    if alternatives is not None:
        single = mode == "slava" and len(targets) == 1 and targets[0].password == "-"
        v3 = (mode == "slava_v3" and len(alternatives) >= 1
              and len(targets) == RANDOM_BOTS_PER_SERVER * len(alternatives)
              and all(isinstance(t.password, str) and re.fullmatch(r"[0-9]{6}", t.password)
                      for t in targets))
        if not (single or v3):
            raise PanelError("Автоподбор доступен только для новых персонажей Дяди Славы.")
    paired = mode == "slava_pairs"
    if paired and (len(targets) != PAIR_TOTAL or alternatives is not None):
        raise PanelError("Для запуска 10×2 нужны десять пар сохранённых персонажей.")
    use_proxy = proxy_enabled()
    proxy = proxy_address() if use_proxy else None
    if use_proxy and not proxy:
        raise PanelError("Проверьте адрес прокси в настройках Telegram-бота.")
    tutorial = paired or mode in ("slava", "slava_v3") or (mode == "auto" and load_settings().get("tutorial") is True)
    # All previous clients have exited. Finish reading their snapshots before reusing a profile.
    await finish_account_delivery(shared)
    stop_messages(shared)
    shared.setdefault("bots", {}).clear()
    shared.pop("account_deliveries", None)
    shared.update(batch=secrets.token_hex(8), batch_total=len(targets), batch_attempted=0,
                  batch_note="Подготовка запуска", stop_launch=False, paired=paired,
                  random_servers=random_batch,
                  endpoint="" if paired or random_batch else targets[0].endpoint)
    progress = await announce() if announce else None
    shared["launch_task"] = asyncio.create_task(
        run_batch(shared, targets, mode, progress, proxy, tutorial, alternatives=alternatives)
    )
    endpoint = os.environ.get("BOT_AUTOTEXT_TEST_ENDPOINT")
    texts, interval = message_options()
    if mode == "auto" and auto_messages_enabled() and texts and endpoint == shared["endpoint"]:
        shared["message_bot"] = "auto"
        shared["message_task"] = asyncio.create_task(periodic_auto_messages(shared, texts, interval, endpoint))


async def run_batch(shared, targets, mode, progress, proxy=None, tutorial=False, *, alternatives=None):
    quick = alternatives is not None
    paired = mode == "slava_pairs"
    entries = shared["bots"]
    failed = []
    previous = progress.text if progress else None

    async def publish(header="Поочерёдный запуск", *, interrupted=False):
        nonlocal previous
        if interrupted:
            shared["stop_launch"] = True
        shared["batch_note"] = header
        if progress is None:
            return
        text = "📡 Статус подключений\n\n" + header + "\n\n" + batch_summary(shared)
        if text != previous:
            try:
                await progress.edit_text(text)
                previous = text
            except TelegramError:
                pass

    try:
        for number, target in enumerate(targets, 1):
            if shared["stop_launch"]:
                break
            ip, port, nick, password = target.ip, target.port, target.nick, target.password
            snapshot = resource_snapshot(shared)
            if snapshot is not None and snapshot[-1] == 0:
                await publish("Очередь остановлена: недостаточно свободной RAM с учётом резерва", interrupted=True)
                return
            if proxy:
                await publish(f"Проверка SOCKS5 перед ботом #{number}")
                results = await asyncio.to_thread(configured_test, proxy)
                if shared["stop_launch"]:
                    break
                if len(results) != 4 or not all(line.startswith("✅") for line in results):
                    await publish("Очередь остановлена: прокси не прошёл UDP-проверку", interrupted=True)
                    return
            login_mode = "existing" if paired else mode
            if mode in ("slava", "slava_v3"):
                if quick:
                    # Автоподбор всегда регистрирует нового персонажа: у одиночного
                    # запуска пароль ещё не задан ("-"), у «Дяди Славы 3» он уже
                    # сгенерирован и должен остаться тем же при смене ника/сервера.
                    login_mode = "auto"
                    if password == "-":
                        password = None
                else:
                    login_mode = "auto" if password == "-" else "existing"
                    if login_mode == "auto":
                        password = None
            # Ретрай не должен случайно вернуть ник другого бота этой же группы.
            used = {item.nick.casefold() for item in targets}
            reason = ""
            attempts = MAX_ATTEMPTS if quick else 1
            for attempt in range(1, attempts + 1):
                endpoint = f"{ip}:{port}"
                if quick:
                    shared["endpoint"] = endpoint
                prefix = f"Бот #{number} · " if quick and len(targets) > 1 else ""
                header = (f"{reason}{prefix}Подключение · {nick} · {endpoint} ({attempt}/{MAX_ATTEMPTS})"
                          if quick else f"Подключение бота #{number} из {len(targets)} · {endpoint}")
                await publish(header)
                if shared["stop_launch"] or (quick and entries.get(number, {}).get("cancelled")):
                    break
                if paired and saved_target(rakbot.profile_path(ip, port, nick)) != target:
                    await publish(f"Очередь остановлена: проверьте профиль {nick} на {endpoint}", interrupted=True)
                    return
                new_account = (mode in ("slava", "slava_v3") and login_mode == "auto"
                               and (quick or len(targets) == 1)
                               and not rakbot.profile_path(ip, port, nick).exists())
                shared["batch_attempted"] = number
                try:
                    process, status = await asyncio.to_thread(
                        rakbot.launch, ip, port, nick, login_mode, password, proxy, tutorial, quick=quick)
                except Exception as exc:
                    logging.getLogger(__name__).error("RakBot launch failed: %s", type(exc).__name__)
                    if quick:
                        await publish("Не удалось запустить игровой процесс")
                        if len(targets) == 1:
                            return
                        failed.append(number)
                    break
                entry = {"process": process, "status": status, "nick": nick,
                         "endpoint": endpoint, "proxy": bool(proxy), "tutorial_enabled": tutorial,
                         "story": paired or mode in ("slava", "slava_v3"), "registering": login_mode == "auto",
                         "new_account": new_account}
                if len(targets) > 1:
                    # У большой группы одинаковое имя файла путало бы вложения.
                    entry["account_file"] = f"account_{nick}_{ip}_{port}.json"
                if quick and entries.get(number, {}).get("cancelled"):
                    await stop_process(entry)
                    break
                entries[number] = entry
                deadline = asyncio.get_running_loop().time() + 60
                while not shared["stop_launch"] and process.poll() is None:
                    await publish(header)
                    state = read_state(entry)
                    if state in ("authenticated", "submitted"):
                        break
                    if state == "registration_pending":
                        header = f"{reason}{prefix}Регистрация отправлена · жду подтверждения игры · {nick} · {endpoint}"
                    if state in ("timeout", "closed", "error", "registration_required", "nickname_taken",
                                 "registration_conflict", "server_queue", "connection_failed", "disconnected",
                                 "stopped", "handshake_timeout", "connection_rejected", "transport_error", "server_timeout"):
                        await stop_process(entry)
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        entry["launch_timeout"] = True
                        await stop_process(entry)
                        break
                    await asyncio.sleep(1)
                if not quick or shared["stop_launch"] or entry.get("cancelled"):
                    break
                # A rejected worker can exit between polls. Read its final snapshot too.
                state = read_state(entry)
                if state not in ("nickname_taken", "server_queue"):
                    if state == "authenticated":
                        result = "Вход подтверждён"
                    elif state == "submitted" and read_state_info(entry).get("account_confirmed"):
                        result = "Новый аккаунт создан, начинаю сюжет"
                    elif state == "submitted":
                        result = "Регистрация отправлена, жду подтверждения"
                    elif state == "registration_conflict":
                        result = "Не удалось подтвердить создание нового аккаунта. Вход отменён"
                    else:
                        result = "Подключение не удалось. Подробности в статусе"
                    await publish(f"{result} · {nick} · {endpoint}")
                    if len(targets) == 1:
                        return
                    # В группе отказ одного бота не останавливает остальных.
                    if state not in ("authenticated", "submitted"):
                        failed.append(number)
                    break
                if attempt == MAX_ATTEMPTS or (state == "server_queue" and not any(
                        choice != (ip, port) for choice in alternatives or ())):
                    await publish("Ник занят. Повторите запуск позже." if state == "nickname_taken"
                                  else "Нет свободного сервера без очереди. Повторите запуск позже.")
                    if len(targets) == 1:
                        return
                    failed.append(number)
                    break
                if state == "server_queue":
                    # У одиночного запуска это следующий сервер из списка, у группы
                    # из пятидесяти — другой сервер того же случайного пула.
                    choice = next(item for item in alternatives if item != (ip, port))
                    alternatives.remove(choice)
                    ip, port = choice
                    reason = "На сервере очередь, меняю сервер. "
                else:
                    reason = "Ник занят, меняю ник. "
                used.add(nick.casefold())
                nick = rakbot.random_nick(ip, port, used)
            if not shared["stop_launch"] and number < len(targets):
                deadline = asyncio.get_running_loop().time() + LAUNCH_INTERVAL
                while not shared["stop_launch"]:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    await publish(f"Следующий бот #{number + 1} через {math.ceil(remaining)} сек.")
                    await asyncio.sleep(min(1, max(0, deadline - asyncio.get_running_loop().time())))
        if shared["stop_launch"] or (quick and len(targets) == 1):
            await publish("Запуск остановлен")
        elif failed:
            numbers = ", ".join(f"#{number}" for number in failed)
            await publish(f"Очередь запуска завершена. Не запустились боты: {numbers}")
        else:
            await publish("Очередь запуска завершена")
    except Exception as exc:
        logging.getLogger(__name__).error("Batch launch failed: %s", type(exc).__name__)
        await publish("Ошибка очереди запуска", interrupted=True)
    finally:
        targets.clear()
        # A quick launch may have retried with another nickname or server.
        # Watch each final worker so every new account gets its own receipt.
        sender = shared.get("account_sender")
        if sender:
            deliveries = shared.setdefault("account_deliveries", {})
            for number, entry in entries.items():
                if entry.get("new_account"):
                    task = asyncio.create_task(send_account_on_exit(entry, sender))
                    deliveries[number] = task
                    shared["account_delivery_task"] = task


async def cancel_launch(shared):
    shared["stop_launch"] = True
    task = shared.get("launch_task")
    if task is not None and not task.done():
        await task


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
        server = f" · {entry['endpoint']}" if shared.get("paired") or shared.get("random_servers") else ""
        rows.append([(f"{icon} #{number} — {entry['nick']}{server}", f"b:{shared['batch']}:{number}:status")])
    navigation = []
    if page:
        navigation.append(("◀", f"status:page:{page - 1}"))
    if page < last_page:
        navigation.append(("▶", f"status:page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([("🔄 Обновить", f"status:page:{page}"), ("↩ Меню", "menu")])
    body = "📊 Статус ботов\n\n🌐 Подключения\n" + batch_summary(shared) + "\n\n📈 Ресурсы\n" + resource_summary(shared) + memory_summary(shared) + "\n\nВыберите бота для просмотра аккаунта и обучения."
    if last_page:
        body += f"\nСтраница {page + 1}/{last_page + 1}"
    await show_screen(update, body, reply_markup=keyboard(rows))


def bot_keyboard(context, number, entry):
    prefix = f"{context.bot_data['batch']}:{number}"
    rows = [[("🔄 Обновить", f"b:{prefix}:status"), ("📋 Логи", f"b:{prefix}:logs")],
            [("🎮 Управление", f"b:{prefix}:control")]]
    if entry.get("tutorial_enabled"):
        rows.append([("ЛОГ" if entry.get("story") else "📋 Этапы обучения", f"b:{prefix}:tutorial")])
    if entry["process"].poll() is None:
        active = context.bot_data.get("message_bot") == number and message_running(context.bot_data)
        rows.append([(("⏹ Стоп автотекста" if active else "▶ Автотекст"), f"b:{prefix}:autotext")])
        rows.append([("⏹ Остановить", f"b:{prefix}:stop")])
        details = read_status(entry)
        if details.get("story_source"):
            rows.extend([
                [("Пауза сюжета", f"b:{prefix}:tutorial_pause"),
                 ("Продолжить", f"b:{prefix}:tutorial_resume")],
                [("Пикап", f"b:{prefix}:tutorial_pickup"),
                 ("Взаимодействие", f"b:{prefix}:tutorial_interact")],
            ])
        options = details.get("spawn_options")
        if isinstance(options, list):
            for item in options:
                if type(item) is int and 0 <= item <= 999999999:
                    rows.append([(f"Спавн {item}", f"b:{prefix}:spawn:{item}")])
    rows.append([("↩ Все боты", "status"), ("↩ Меню", "menu")])
    return keyboard(rows)


def format_private_status(number, entry):
    headings = ("🤖 Бот #", "🌐 Подключение", "📚 Дядя Слава", "👤 Персонаж")
    text = "\n".join(f"<b>{escape(line)}</b>" if line.startswith(headings) else escape(line)
                     for line in format_status(number, entry).splitlines())
    delivery = entry.get("account_delivery")
    if delivery == "sent":
        text += "\n\nФайл account.json отправлен в личный чат."
    elif delivery == "failed":
        text += "\n\nДоставка account.json не подтверждена. Файл сохранён на хостинге."
    elif delivery == "invalid":
        return text + "\n\nФайл account.json не прошёл проверку и не отправлен."
    if entry.get("story") and (not entry.get("registering") or not read_status(entry).get("account_confirmed")):
        return text
    try:
        account = json.loads(entry["status"].with_name("account.json").read_text())
        password = account.get("password")
        if account.get("nick") != entry["nick"] or not isinstance(password, str) or not password:
            raise ValueError()
    except (OSError, ValueError, AttributeError):
        password_line = "Пароль: недоступен"
    else:
        password_line = 'Пароль: "<tg-spoiler>' + escape(password) + '</tg-spoiler>"'
    return text.replace("\n<b>🌐 Подключение</b>", "\n" + password_line + "\n\n<b>🌐 Подключение</b>", 1)


def tutorial_summary(details, enabled):
    state = details.get("tutorial")
    task = details.get("tutorial_task")
    labels = {
        "waiting_quest": "⏳ Ожидание задания",
        "waiting_checkpoint": "⏳ Поиск точки задания",
        "walk_started": "🚶 Движение запрошено",
        "interaction_requested": "⏳ Взаимодействие передано движку; ждём диалог NPC",
        "interaction_failed": "⚠️ Ошибка вызова взаимодействия",
        "npc_answered": "💬 Ответ NPC отправлен",
        "kiosk_pickup_requested": "⏳ Взаимодействие с киоском; ждём меню еды",
        "kiosk_pickup_failed": "⚠️ Ошибка взаимодействия с киоском",
        "kiosk_menu_open": "🍔 Получено меню еды; требуется выбор",
        "walk_failed": "⚠️ Ошибка запуска движения",
        "manual_stage": "✋ Требуется ручное действие",
        "skip_attempted": "⏳ Запрошен пропуск обучения",
        "confirmation_sent": "💬 Подтверждение пропуска отправлено",
        "confirmation_failed": "⚠️ Ошибка подтверждения пропуска",
        "skip_error": "⚠️ Ошибка пропуска",
        "waiting_button": "⏳ Ожидание кнопки пропуска",
    }
    character = details.get("character") or {}
    if state == "walk_started":
        action = ("🚶 Движется к цели" if character.get("target") is not None else
                  "⏳ Движение остановилось, ждём игровое событие")
    else:
        action = labels.get(state, "⏳ Ожидание данных" if enabled else "Автопрохождение выключено")
    lines = ["📚 Дядя Слава", "Автопрохождение: " + ("включено" if enabled else "выключено")]
    if task:
        lines.append("Задание: " + str(task)[:300])
    progress = details.get("story_progress") or {}
    if enabled and progress:
        lines.append(f"Этап {progress.get('stage', 0)} из {progress.get('total', '?')}")
        problem = progress.get("blocked") or progress.get("unmapped")
        if progress.get("completed"):
            lines.append("Игра подтвердила завершение обучения")
        elif problem:
            lines.append("Пауза · " + str(problem)[:300])
        else:
            lines.append(str(details.get("story_action_status") or action)[:300])
    else:
        lines.append("Этап: " + action)
    trace = details.get("tutorial_trace") or []
    if enabled and trace:
        lines.append("Последнее событие: " + " ".join(str(trace[-1]).split())[:250])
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
        "submitted": "Новый аккаунт создан" if details.get("account_confirmed") else "Регистрация отправлена",
        "closed": "Диалог авторизации закрыт",
        "timeout": "Тайм-аут авторизации",
        "connection_failed": "Не удалось подключиться",
        "handshake_timeout": "Тайм-аут рукопожатия",
        "connection_rejected": "Соединение отклонено",
        "transport_error": "Ошибка сетевого транспорта",
        "server_timeout": "Сервер перестал присылать пакеты",
        "disconnected": "Соединение потеряно",
        "stopped": "Остановлен",
        "error": "Ошибка движка",
        "registration_required": "Требуется регистрация",
        "registration_pending": "Ожидаю подтверждения нового аккаунта",
        "registration_conflict": "Сервер не подтвердил новую регистрацию. Вход отменён",
        "nickname_taken": "Ник уже занят",
        "server_queue": "На сервере очередь или нет мест",
    }
    if not alive:
        heading = f"🔴 Процесс завершён (код {process.returncode})"
    elif in_world:
        heading = "🟢 В игре — получены координаты и игровые задания"
    elif state == "authenticated":
        heading = "🟢 Авторизован — ожидаются игровые данные"
    elif state in ("idle", "registering", "logging_in", "submitted", "registration_pending"):
        heading = "🟡 Соединение установлено — ожидание игровых данных"
    elif state in ("connecting",):
        heading = "🟡 Подключение"
    else:
        heading = "🔴 " + labels.get(state, "Неизвестное состояние")
    route = "SOCKS5" if entry.get("proxy") else "напрямую"
    lines = [f"🤖 Бот #{number}", f"Ник: {entry['nick']}", f"Сервер: {entry['endpoint']}",
             "🌐 Подключение", heading, "Транспорт: " + route,
             "Авторизация: " + labels.get(state, "Неизвестное состояние")]
    if state == "submitted" and in_world:
        lines[-1] += " (игровые данные уже получены)"
    if details.get("spawn_queued") and not in_world:
        lines.append("Запрос спавна передан движку")
    if details.get("spawn_options") is not None:
        lines.append("Выбор спавна: " + json.dumps(details["spawn_options"], ensure_ascii=False)[:500])
    failure = details.get("failure")
    if isinstance(failure, dict):
        lines.append(f"Ошибка: {failure.get('stage', '?')} — {failure.get('reason', '?')}"[:350])
    if entry.get("launch_timeout"):
        lines.append("Превышено время ожидания входа (60 сек.)")
    lines.extend(["", tutorial_summary(details, entry.get("tutorial_enabled"))])
    character = details.get("character") or {}
    coords = character.get("position") or details.get("position")
    if character or coords is not None:
        lines.extend(["", "👤 Персонаж"])
        if isinstance(coords, list) and len(coords) == 3 and all(isinstance(v, (int, float)) for v in coords):
            lines.append("Позиция: " + ", ".join(f"{v:.2f}" for v in coords))
        if character.get("health") is not None:
            lines.append(f"Здоровье: {character['health']}")
        if character.get("money") is not None:
            lines.append(f"Баланс: {character['money']}")
    if alive:
        rss = process_rss_kib(process.pid)
        if rss is not None:
            lines.extend(["", f"📈 RAM (RSS): {rss / 1024:.1f} МиБ"])
    return "\n".join(lines)


def read_state_info(entry):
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
    try:
        return json.loads(entry["status"].read_text())
    except (OSError, ValueError, KeyError):
        return {}


async def logs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    entry = selected_bot(context, context.args)
    if entry is None:
        await show_screen(update, "Укажите /logs НОМЕР_БОТА. Номера доступны в /status.")
        return
    events = read_status(entry).get("events", [])
    number = next(number for number, item in bots(context).items() if item is entry)
    await show_long_screen(update, f"📋 Логи — #{number} {entry['nick']}", "\n".join(events) if events else "Событий пока нет.", bot_keyboard(context, number, entry))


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
    path = entry["status"].with_name("spawn_request.json")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"id": int(args[-1])}))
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


async def stop_one(shared, number):
    if shared.get("message_bot") == number:
        stop_messages(shared)
    shared["bots"][number]["cancelled"] = True
    await stop_process(shared["bots"][number])
    if shared["bots"][number].get("new_account"):
        await finish_account_delivery(shared, number)


async def stop_all(shared):
    stop_messages(shared)
    await cancel_launch(shared)
    await asyncio.gather(*(stop_process(entry) for entry in shared.get("bots", {}).values()))
    await finish_account_delivery(shared)
    if shared.get("batch"):
        shared["batch_note"] = "Группа остановлена"


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    entries = bots(context)
    async with batch_lock(context.bot_data):
        if context.args:
            query = update.callback_query
            if query and query.data.split(":")[1:2] != [context.bot_data.get("batch")]:
                await show_screen(update, "Группа изменилась. Откройте статус заново.", reply_markup=menu())
                return
            entry = selected_bot(context, context.args)
            if entry is None:
                await show_screen(update, "Укажите номер бота из /status.")
                return
            number = next(number for number, item in entries.items() if item is entry)
            await stop_one(context.bot_data, number)
            await show_screen(update, f"⏹ Бот #{number} — {entry['nick']} остановлен.", reply_markup=bot_keyboard(context, number, entry))
            return
        await stop_all(context.bot_data)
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
    if entry["process"].poll() is not None:
        await show_screen(update, "Процесс не работает.", reply_markup=markup)
        return
    path = entry["status"].with_name("control_request.json")
    if path.exists():
        await show_screen(update, "Предыдущее действие ещё ожидает обработки.", reply_markup=markup)
        return
    job = {"action": action, "value": value, "time": time.time()}
    if dialog:
        job.update(dialog_id=dialog.get("dialog_id"), dialog_updated=dialog.get("updated_at"))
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
                      "Диагностика взаимодействия": details.get("tutorial_interaction_check"),
                      "Транспорт обучения (UTC)": details.get("tutorial_transport")}
        else:
            values = {"ID": character.get("id"), "Здоровье": character.get("health"),
                      "Броня": character.get("armour"), "Баланс": character.get("money"),
                      "Скин": character.get("skin"), "Интерьер": character.get("interior"),
                      "Состояние": character.get("sync"), "Управление заблокировано": details.get("frozen")}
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
    if action.startswith("slava-count:"):
        data = context.user_data
        if (data.get("step") != "count" or data.get("mode") != "slava" or
                action.split(":")[1:-1] != [data.get("wizard")]):
            await query.answer("Выбор устарел. Откройте /start.", show_alert=True)
            return
    if action.startswith("count:") and (context.user_data.get("step") != "count" or context.user_data.get("mode") != "auto"):
        await query.answer("Выбор устарел. Откройте /start.", show_alert=True)
        return
    if action == "saved" and context.user_data.get("step") != "password":
        await query.answer("Кнопка устарела. Откройте /start.", show_alert=True)
        return
    try:
        await query.answer()
    except TelegramError:
        logging.getLogger(__name__).warning("Could not acknowledge Telegram callback")
    context.args = []
    if action == "menu":
        await start(update, context)
    elif action in ("mode:existing", "mode:auto", "mode:slava", "mode:slava_manual",
                    "mode:slava_v2", "mode:slava_new", "mode:slava_v3", "mode:slava_pairs"):
        await begin_mode(update, context, action.split(":")[1])
    elif action.startswith("pairs-start:"):
        await confirm_pairs(update, context, action.split(":", 1)[1])
    elif action.startswith("slava-count:"):
        await set_count(update, context, action.rsplit(":", 1)[1])
    elif action.startswith("count:"):
        await set_count(update, context, action.split(":", 1)[1])
    elif action == "saved":
        data = context.user_data
        if data.get("step") == "password" and rakbot.profile_path(data["ip"], data["port"], data["pending_nick"]).is_file():
            await accept_password(update, context, None)
    elif action in ("settings", "settings:proxy", "settings:tutorial"):
        await show_settings(update, context, toggle=(action == "settings:proxy"), tutorial_toggle=(action == "settings:tutorial"))
    elif action == "settings:proxy_address":
        context.user_data.clear()
        context.user_data["step"] = "proxy_address"
        await show_screen(update, "Введите адрес своего или доверенного SOCKS5-прокси: IP:порт либо socks5://логин:пароль@IP:порт. Для удаления — «Очистить». Telegram не является защищённым хранилищем паролей.", reply_markup=keyboard([[("↩ Назад", "settings")]]))
    elif action in ("settings:proxy_check", "settings:proxy_local"):
        context.user_data.clear()
        if context.bot_data.get("proxy_check_running"):
            await show_screen(update, "Проверка уже выполняется.", reply_markup=keyboard([[("↩ Настройки", "settings")]]))
            return
        local = action == "settings:proxy_local"
        proxy = proxy_address() if not local else None
        if not local and not proxy:
            await show_screen(update, "Адрес не задан. Укажите доверенный прокси или выберите «Тестовый прокси».", reply_markup=keyboard([[("↩ Настройки", "settings")]]))
            return
        context.bot_data["proxy_check_running"] = True
        try:
            title = "🧪 Локальный тест SOCKS5" if local else "🔍 Проверка SOCKS5"
            result = await asyncio.to_thread(local_test) if local else await asyncio.to_thread(configured_test, proxy)
            note = ("Только localhost; внешний IP не меняется." if local else
                    "Один DNS-запрос через UDP. Совместимость с игровым сервером не проверяется.")
            await show_screen(update, title + "\n\n" + "\n".join(result) + "\n\n" + note,
                                           reply_markup=keyboard([[("↩ Настройки", "settings")]]))
        except OSError:
            await show_screen(update, "Не удалось запустить сетевой тест.", reply_markup=keyboard([[("↩ Настройки", "settings")]]))
        finally:
            context.bot_data.pop("proxy_check_running", None)
    elif action in ("settings:texts", "settings:text_list", "settings:text_interval", "settings:text_stop", "settings:text_auto"):
        await show_message_settings(update, context, action)
    elif action == "resources":
        await show_screen(update, "Ресурсы хостинга\n\n" + resource_summary(context.bot_data) + memory_summary(context.bot_data), reply_markup=menu())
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
        elif parts[3] in ("tutorial_pause", "tutorial_resume", "tutorial_pickup", "tutorial_interact") and len(parts) == 4:
            entry = selected_bot(context, context.args)
            if entry is None or not read_status(entry).get("story_source"):
                await show_screen(update, "Сюжет не запущен.", reply_markup=menu())
                return
            await queue_control(update, context, entry, int(parts[2]), parts[3])
        elif parts[3] == "tutorial" and len(parts) == 4:
            entry = selected_bot(context, context.args)
            if entry is None:
                await show_screen(update, "Бот не найден.", reply_markup=menu())
                return
            details = read_status(entry)
            trace = details.get("tutorial_trace") or []
            if entry.get("story"):
                info = dict(entry, online=world_evidence(details), server_queue=details.get("server_queue"),
                            event=details.get("state"))
                body = format_story_log(int(parts[2]), info, details, entry["process"].poll() is None)
            else:
                body = tutorial_summary(details, True) + "\n\n" + "\n".join(str(line) for line in reversed(trace[-30:]))
            await show_long_screen(update, "📋 Дядя Слава — этапы", body, bot_keyboard(context, int(parts[2]), entry))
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


def panel_state(shared):
    """Expose a bounded set of status fields. Never return worker or account files."""
    cards = []
    for number, entry in shared.get("bots", {}).items():
        proc = entry["process"]
        rss = process_rss_kib(proc.pid) if proc.poll() is None else None
        cards.append(bot_card(number, entry, read_status(entry), rss))
    task = shared.get("launch_task")
    starting = task is not None and not task.done()
    total = shared.get("batch_total", len(cards))
    attempted = shared.get("batch_attempted", len(cards))
    budget = memory_budget()
    memory = None
    if budget:
        used, limit = budget
        rss_samples = [int(card["ram"] * 1024) for card in cards if card["ram"] is not None]
        reserve, _, slots = launch_headroom(budget, rss_samples)
        memory = dict(used=round(used / MIB, 1), limit=round(limit / MIB, 1),
                      reserve=round(reserve / MIB, 1), slots=slots)
    settings = load_settings()
    return {
        "batch": shared.get("batch"), "total": total, "starting": starting,
        "paired": shared.get("paired", False),
        "randomServers": shared.get("random_servers", False),
        "multiServer": bool(shared.get("paired") or shared.get("random_servers")),
        "endpoint": shared.get("endpoint", ""), "note": shared.get("batch_note", ""),
        "queued": max(0, total - attempted) if starting and not shared.get("stop_launch") else 0,
        "failed": max(0, attempted - len(cards)) if not starting else 0,
        "bots": cards, "memory": memory, "limits": panel_limits(),
        "settings": {"proxy": settings.get("proxy") is True, "proxyReady": proxy_configured(),
                     "tutorial": settings.get("tutorial") is True},
    }


def panel_limits():
    # Отдельный режим «Дядя Слава 3» сюда не входит: у него свой action,
    # а разбор обычной формы запуска принимает только эти три режима.
    return {"slava": mode_limit("slava"), "existing": 1, "auto": mode_limit("auto")}


async def panel_action(shared, data):
    action = data.get("action")
    async with batch_lock(shared):
        if "batch" not in data or data["batch"] != shared.get("batch"):
            raise PanelError("Группа изменилась. Обновите список ботов.", 409)
        if action == "preview_pairs":
            return {"pairs": pair_preview(await prepare_pairs(shared))}
        if action == "start_slava_new":
            if set(data) != {"action", "batch"}:
                raise PanelError("Сервер и данные нового персонажа бот выбирает сам.")
            await start_quick_slava(shared)
        elif action == "start_slava_v3":
            if set(data) != {"action", "batch"}:
                raise PanelError("Серверы, ники и пароли ботов «Дяди Славы 3» выбирает сам.")
            await start_quick_slava_v3(shared)
        elif action == "start_pairs":
            if set(data) != {"action", "batch", "pairs"}:
                raise PanelError("Подтвердите выбранные пары без дополнительных параметров.")
            await start_pairs(shared, data["pairs"])
        elif action == "start":
            if batch_running(shared):
                raise PanelError("Сначала остановите текущую группу.", 409)
            if data.get("quick") is True:
                if (data.get("mode") != "slava" or type(data.get("count")) is not int or data["count"] != 1
                        or data.get("accounts") or data.get("endpoint")):
                    raise PanelError("Автоподбор доступен для одного нового персонажа Дяди Славы.")
                await start_quick_slava(shared)
            else:
                accounts, ip, port, mode = parse_launch(data, panel_limits())
                targets = [LaunchTarget(ip, port, *account) for account in accounts]
                await start_batch(shared, targets, mode)
        elif action == "stop_all":
            await stop_all(shared)
        elif action == "stop":
            number = data.get("id")
            if type(number) is not int or number not in shared.get("bots", {}):
                raise PanelError("Бот не найден.", 404)
            await stop_one(shared, number)
        elif action == "settings":
            name, enabled = data.get("name"), data.get("enabled")
            if name not in ("proxy", "tutorial") or type(enabled) is not bool:
                raise PanelError("Проверьте настройку.")
            if name == "proxy" and enabled and not proxy_configured():
                raise PanelError("Сначала укажите адрес прокси в настройках Telegram-бота.")
            try:
                save_settings(**{name: enabled})
            except OSError:
                raise PanelError("Не удалось сохранить настройку.") from None
        else:
            raise PanelError("Неизвестное действие.")
        return panel_state(shared)


async def init_panel(app):
    # Chat-only deployments use the same fixed owner as the optional Mini App.
    owner = int(os.environ["BOT_OWNER_ID"])
    if owner <= 0:
        raise ValueError("BOT_OWNER_ID must be a positive Telegram user ID")
    shared = app.bot_data
    shared["account_sender"] = partial(app.bot.send_document, chat_id=owner)
    url = panel_url()
    if not url:
        return
    shared["web_runner"] = await serve(
        url, os.environ["BOT_TOKEN"], owner,
        lambda: panel_state(shared), lambda data: panel_action(shared, data),
    )
    try:
        await app.bot.set_chat_menu_button(
            chat_id=owner, menu_button=MenuButtonWebApp(text="RakBot", web_app=WebAppInfo(url))
        )
    except TelegramError:
        # The owner may not have opened the chat yet. /start also has an inline button.
        logging.getLogger(__name__).warning("Не удалось обновить меню чата. Кнопка панели доступна в /start.")


async def shutdown(app):
    runner = app.bot_data.pop("web_runner", None)
    if runner is not None:
        await runner.cleanup()
    async with batch_lock(app.bot_data):
        await stop_all(app.bot_data)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    int(os.environ["BOT_OWNER_ID"])
    max_bots()
    app = (Application.builder().token(os.environ["BOT_TOKEN"])
           .post_init(init_panel).post_stop(shutdown).build())
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("status", status_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("stop", stop_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("logs", logs_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("spawn", spawn_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, receive_text))
    app.add_error_handler(error_handler)
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
