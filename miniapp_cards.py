"""Public Mini App view of a worker snapshot."""

import math
import re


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


_PENDING = {
    "connecting": "Подключение", "idle": "Ожидание входа",
    "registering": "Регистрация", "logging_in": "Авторизация",
    "authenticated": "Ожидание игровых данных", "submitted": "Регистрация отправлена",
    "registration_pending": "Ожидание подтверждения регистрации",
}
_ERRORS = {
    "closed": "Диалог входа закрыт", "timeout": "Тайм-аут входа",
    "connection_failed": "Нет соединения", "handshake_timeout": "Тайм-аут подключения",
    "connection_rejected": "Соединение отклонено", "transport_error": "Ошибка сети",
    "server_timeout": "Сервер не отвечает", "disconnected": "Соединение потеряно",
    "error": "Ошибка движка", "registration_required": "Нужна регистрация",
    "nickname_taken": "Ник уже занят",
    "registration_conflict": "Новый аккаунт не подтверждён. Вход отменён",
    "server_queue": "На сервере очередь или нет мест",
}
_PRIVATE = re.compile(r"password|passwd|парол|token|токен|authorization|://[^ ]+@|\S+:\S+@|\d{6,}:[\w-]{25,}", re.I)


def _text(value, limit=240):
    if not isinstance(value, str) or _PRIVATE.search(value[:512]):
        return ""
    return " ".join(value[:limit].split())


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    if type(value) is int and abs(value) < 2**53 or type(value) is float and math.isfinite(value):
        return value


def _position(value):
    if isinstance(value, list) and len(value) == 3 and all(_number(v) is not None for v in value):
        return value.copy()


def bot_card(number, entry, details, rss_kib):
    entry, details = _mapping(entry), _mapping(details)
    character = _mapping(details.get("character"))
    progress = _mapping(details.get("story_progress"))
    route = _mapping(details.get("story_route"))
    failure = _mapping(details.get("failure"))
    process = entry.get("process")
    alive = callable(getattr(process, "poll", None)) and process.poll() is None
    state = _text(details.get("state"), 48) or "connecting"
    task = _text(details.get("tutorial_task"))
    screen = details.get("screen_text")
    snapshot = dict(details, position=_position(details.get("position")), tutorial_task=task,
                    screen_text=screen if isinstance(screen, list) else [])
    online = alive and world_evidence(snapshot)
    problem = _text(failure.get("reason")) or _ERRORS.get(state, "")
    if entry.get("launch_timeout") and not online and not problem:
        problem = "Тайм-аут входа"
    if not alive or state == "stopped":
        label = "Остановлен"
    elif online:
        label = "В игре"
    elif problem:
        label = _ERRORS.get(state, "Тайм-аут входа" if entry.get("launch_timeout") else "Ошибка")
    elif state == "submitted" and details.get("account_confirmed") is True:
        label = "Новый аккаунт создан"
    else:
        label = _PENDING.get(state, "Неизвестный статус")

    events = []
    for key in ("events", "tutorial_trace"):
        lines = details.get(key)
        if isinstance(lines, list):
            events.extend(filter(None, map(_text, lines[-8:])))
    stage, total = progress.get("stage"), progress.get("total")
    rss = _number(rss_kib)
    return {
        "id": number, "nick": _text(entry.get("nick"), 48), "endpoint": _text(entry.get("endpoint"), 128),
        "mode": "slava" if entry.get("story") else "auto" if entry.get("registering") else "existing",
        "proxy": bool(entry.get("proxy")), "alive": alive, "online": online,
        "state": state, "label": label, "task": task, "action": _text(details.get("story_action_status")),
        "problem": problem or _text(progress.get("blocked")) or _text(progress.get("unmapped")),
        "stage": _number(stage) if type(stage) is int else None,
        "total": _number(total) if type(total) is int else None,
        "completed": progress.get("completed") is True,
        "health": _number(character.get("health")), "money": _number(character.get("money")),
        "ram": round(rss / 1024, 1) if rss is not None and rss >= 0 else None,
        "position": _position(character.get("position")) or snapshot["position"],
        "remaining": _number(route.get("remaining")), "events": events,
    }
