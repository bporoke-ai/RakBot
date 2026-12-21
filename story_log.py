"""Данные последнего отчёта игрового процесса."""
import math
from story_gps import point
from story_reference import reference_matches
from story_reference_routes import tracks
from story_report import STAGES, finish_evidence, money_verified, route_evidence, work_evidence
from transport_diagnostics import reliability_label


def route_line(details):
    route = route_evidence(details)
    index, total = route.get("index", 0), route.get("total", 0)
    if not 1 <= index <= total:
        return ""
    if "reference" in route:
        name = tracks()[route["reference"]]["name"]
    else:
        name = "По маршруту"
    label = f"{name} · точка {index}/{total}"
    if "remaining" in route:
        label += f" · осталось {route['remaining']:.1f} м"
    return label


def video_lines(details):
    progress = details.get("story_progress") or {}
    recording = STAGES.get(progress.get("stage_id"))
    if recording and not progress.get("blocked") and not progress.get("unmapped"):
        seconds = recording["seconds"]
        yield f"Запись RakBot · {recording['clip']} · {seconds // 60}:{seconds % 60:02d}"
    matches = reference_matches(details.get("tutorial_task"))
    if matches:
        yield "Возможные места в 39074.mp4 · " + " / ".join(
            f"{m['at_seconds'] // 60}:{m['at_seconds'] % 60:02d} — {m['description']}" for m in matches)


def evidence_lines(details):
    work = work_evidence(details)
    if "fuel_liters" in work and "fuel_cost" in work:
        yield f"Квитанция АЗС · {work['fuel_liters']} л за {work['fuel_cost']} руб."
    elif "fuel_requested_liters" in work:
        yield f"АЗС · запрошено {work['fuel_requested_liters']} л, квитанции пока нет"
    if work.get("canister_next_task"):
        yield "После канистры получено задание войти в магазин"
    if work.get("repair_next_task"):
        yield "После ремкомплекта получено задание выйти из магазина"
    if work.get("repair_hint_closed"):
        yield "Игра закрыла подсказку о ремкомплекте"
    if work.get("mine_wait_input") and not work.get("ore_task_seen"):
        yield "Шахта · нужен ввод на шкале добычи"
    if "ore_delivered_kg" in work:
        yield f"На ленту сдано {work['ore_delivered_kg']} кг руды"
    if "shift_rubles" in work:
        yield f"По итогам смены заработано {work['shift_rubles']} руб."
    finish = finish_evidence(details)
    if finish.get("owned_case_used"):
        yield "Игра подтвердила списание учебного кейса"
    if money_verified(finish):
        yield f"Баланс вырос на {finish['verified_money_delta']} руб. за обучение. Выдача предметов не проверена."
    elif "award_rubles" in finish:
        yield f"Награда за обучение · объявлено {finish['award_rubles']} руб., зачисление не подтверждено"


def location_lines(details, stage):
    character = details.get("character") or {}
    pos = point(character.get("position"))
    target = point(character.get("target"))
    shop = details.get("story_shop") or {}
    lines = []
    if details.get("frozen") is True:
        lines.append("Пауза · сервер заблокировал управление")
    if details.get("story_engine") and stage in ("enter_first", "start_engine", "drive_shop", "medkit_buy"):
        lines.append(clean(details["story_engine"]))
    if shop and stage in ("drive_shop", "medkit_buy", "medkit_use", "exit_shop",
                          "enter_shop", "repair_buy", "exit_second_shop"):
        if not shop.get("inside"):
            door = point(shop.get("target"))
            if door:
                lines.append("Вход в 24/7 · " + coordinates(door, pos))
        lines.extend("• " + clean(event, 140) for event in shop.get("events", [])[-5:])
    if pos:
        lines.append(f"Позиция · {coordinates(pos)} · интерьер {character.get('interior', '?')}")
    gps = details.get("story_gps") or {}
    if gps.get("ambiguous"):
        lines.append("GPS · несколько меток, цель не определена")
    elif (pin := point(gps.get("goal"))):
        lines.append("Метка GPS · " + coordinates(pin, pos))
    route = details.get("story_route") or {}
    goal = point(route.get("goal"))
    if label := route_line(details):
        lines.append(label)
    if goal:
        lines.append("Конец участка · " + coordinates(goal))
        target = target or point(route.get("target"))
    if target and target != goal:
        lines.append("Цель движения · " + coordinates(target, pos))
    return lines


def coordinates(xyz, origin=None):
    text = ", ".join(f"{v:.2f}" for v in xyz)
    return text if not origin else f"{text} · осталось {math.dist(origin, xyz):.2f} м"


def story_infos(shared):
    state = shared.get("levelup") or {}
    if not shared.get("batch") or state.get("batch") != shared["batch"]:
        return {}
    return {n: i for n, i in state.get("infos", {}).items() if i.get("story")}


def clean(value, limit=180):
    return " ".join(str(value).split())[:limit] if value is not None else ""


def format_story_log(number, info, details, alive, compact=False):
    details = details if isinstance(details, dict) else {}
    p = details.get("story_progress") or {}
    lines = [f"#{number} {clean(info.get('nick'), 48)}"]
    if info.get("fatal"):
        status = "Остановлен: " + clean(info.get("event"), 65 if compact else 120)
    elif info.get("stop"):
        status = "Остановлен"
    elif not alive:
        status = ("Процесс завершён" if details else clean(info.get("event"), 65 if compact else 120) or "Ожидает запуска")
    elif info.get("server_queue"):
        status = "Ожидает в очереди сервера"
    elif not info.get("online"):
        status = clean(info.get("event"), 65 if compact else 120) or "Подключение"
    elif p.get("completed"):
        status = "Обучение пройдено"
    elif p.get("blocked"):
        status = "Заблокирован"
    elif p.get("unmapped"):
        status = "Неизвестный этап"
    else:
        status = "В игре"
    lines.append("Статус: " + status)
    failure = details.get("failure") or {}
    if info.get("fatal") and not compact and failure.get("stage") == "open_connection_reply":
        lines[-1] = "Статус: вход не состоялся"
        lines.append("Подключение: " + clean(failure.get("reason"), 350))
    task = clean(details.get("tutorial_task"), 90 if compact else 250)
    prefix = "Задание: " if alive else "Последнее задание: "
    lines.append(prefix + (task or "ещё не получено"))
    stage, total = p.get("stage"), p.get("total")
    if type(stage) is int and type(total) is int and 0 <= stage <= total and total > 0:
        lines.append(f"Этап: {stage}/{total}")
    problem = p.get("blocked") or p.get("unmapped")
    action = problem or details.get("story_action_status") or details.get("tutorial")
    if action:
        lines.append(("Причина: " if problem else "Действие: " if alive else "Последнее действие: ")
                     + clean(action, 65 if compact else 250))
    if not compact:
        lines.extend(location_lines(details, p.get("stage_id")))
        if details.get("story_medkit") and details["story_medkit"] != action:
            lines.append(clean(details["story_medkit"], 190))
        lines.extend(evidence_lines(details))
        if p.get("stage_id") == "kiosk":
            if details.get("story_kiosk"):
                lines.append(clean(details["story_kiosk"], 190))
            if details.get("kiosk_target"):
                lines.append("Цель у киоска · " + clean(details["kiosk_target"], 120))
            counts = details.get("kiosk_menu_events")
            if isinstance(counts, list) and len(counts) == 2:
                lines.append(f"Пакетов меню от игры · {counts[0]}, передано обработчику · {counts[1]}")
            guide = details.get("kiosk_guide")
            if guide and guide.get("sent"):
                status = ("игра прислала закрытие" if guide.get("confirmed")
                          else "запрос закрытия отправлен, ответа игры нет")
                lines.append(f"Подсказка {clean(guide.get('id'), 48)} · {status}")
            transport = (details.get("tutorial_transport") or {}).get("packets") or {}
            for name, request in transport.items():
                if not name.startswith("kiosk_"):
                    continue
                _, method, pickup_id = name.split("_", 2)
                action = {"pickup": "Вход в точку", "guide": "Закрытие подсказки",
                          "repeat": "Нажатие после подсказки", "food": "Выбор блюда"}.get(method, "Взаимодействие")
                if request.get("ack_at"):
                    result = "доставка подтверждена"
                elif request.get("transport_at"):
                    result = "отправлено, жду подтверждения доставки"
                elif request.get("queued_at"):
                    result = "поставлено в очередь"
                else:
                    result = "передано движку, отправка не зафиксирована"
                if method == "guide":
                    delivery = reliability_label(request.get("reliability"))
                    if delivery:
                        result += " · " + delivery
                lines.append(f"• {action} ID {pickup_id} · {result}")
            scan = details.get("pickup_scan") or {}
            if scan.get("state") == "ok":
                lines.append(f"Игровых точек в 25 м · {scan['within_25m']}")
                for pickup in (details.get("nearby_pickups") or [])[:3]:
                    lines.append(f"• ID {pickup['id']}, модель {pickup['model']}, "
                                 f"тип {pickup['type']}, XYZ {pickup['position']}")
            elif scan.get("state") == "error":
                lines.append("Чтение игровых точек завершилось ошибкой " + clean(scan.get("error"), 50))
        if p.get("next_task"):
            lines.append("Следующее задание (по записи): " + clean(p["next_task"], 250))
        lines.extend(video_lines(details))
        trace = details.get("tutorial_trace")
        if isinstance(trace, list) and trace:
            lines.append("Последние события:")
            lines.extend("• " + clean(x, 180) for x in trace[-8:])
        if alive and p.get("stage_id") == "kiosk":
            lines.append("Киоск v4 · игровой процесс" if details.get("kiosk_version") == 4
                         else "⚠️ Версия киоска не совпадает. Обновите все файлы и перезапустите проект.")
        if not alive and details:
            lines.append("Данные последнего снимка; бот сейчас не выполняет задание.")
    return "\n".join(lines)
