"""Conservative tutorial decisions based on observed quest and NPC text."""
import math
import re
from story_gps import point as xyz
from slava_routes import APPROACH_TASK, ARRIVAL


def normalize(text):
    return " ".join(re.sub(r"\{[0-9a-fA-F]{6,8}\}", "", str(text or "")).casefold().replace('"', "'").replace("«", "'").replace("»", "'").split())


SLAVA_TASKS = {APPROACH_TASK, "вернуться к дяде славе"}
KIOSK_TASK = "перекусить в уличном киоске"
WALK_TASKS = SLAVA_TASKS | {
    KIOSK_TASK,
    "подойти к парковке автомобилей",
    "войти в магазин '24/7'",
    "выйти из магазина '24/7'",
    "выйти из магазина",
    "купить аптечку",
    "купить ремонтный набор",
    "купить канистру с бензином",
    "сдайте руду на ленту",
    "войти в шахту",
    "переодеться в рабочую форму",
    "уволиться с работы и сдать форму",
    "выйти из шахты",
}


def npc_answer(task, name, choices, *, slava_reg=False):
    task, name = normalize(task), normalize(name)
    # SLAVA REG can receive the first objective before the two-button
    # greeting. The server chooses button IDs and may reverse their order.
    if not isinstance(choices, (tuple, list)) or len(choices) not in (1, 2):
        return None
    if not all(isinstance(c, dict) and type(c.get("key")) is int and c["key"] >= 0 for c in choices):
        return None
    meeting = slava_reg and task in ("", APPROACH_TASK) and name in ("дядя слава", "дядя слава | обучение")
    buttons = {normalize(c.get("text")): c["key"] for c in choices}
    if len(choices) == 1:
        if meeting or (task in SLAVA_TASKS and name == "дядя слава | обучение"):
            return buttons.get("хорошо")
    elif meeting or (not task and name == "дядя слава"):
        if "отказаться" in buttons and choices[0]["key"] != choices[1]["key"]:
            return next((buttons[s] for s in ("продолжить", "согласиться") if s in buttons), None)
    return None


def walk_target(task, checkpoint, position, sync_state, frozen):
    if normalize(task) not in WALK_TASKS or sync_state != "onfoot" or frozen is True:
        return None
    if not isinstance(checkpoint, (tuple, list)) or len(checkpoint) < 3 or not isinstance(position, (tuple, list)) or len(position) != 3:
        return None
    point = tuple(checkpoint[:3])
    if not all(type(v) in (float, int) and math.isfinite(v) for v in (*position, *point)):
        return None
    distance = math.dist(position, point)
    if not 1.0 < distance <= 40 or abs(position[2] - point[2]) > 4:
        return None
    return point


def is_slava_label(text):
    return normalize(text) in {"дядя слава", "дядя слава подойдите для взаимодействия"}


def slava_positions(labels):
    for label in labels:
        if isinstance(label, dict) and is_slava_label(label.get("text")):
            pos = xyz(label.get("position"))
            if pos is not None:
                yield pos


def slava_marker(icons, labels, position=None):
    """Find a unique server marker corroborated by the named NPC's 3D label."""
    matches = list(slava_positions(labels))
    if position is not None:
        if xyz(position) is None:
            return None
        matches = [point for point in matches if math.dist(position, point) <= 40
                   and abs(position[2] - point[2]) <= 4]
    if len(matches) != 1:
        return None
    candidates = []
    for marker in icons.values():
        if marker.get("type") != 85 or marker.get("style") != 0:
            continue
        point = marker.get("position")
        if not isinstance(point, (tuple, list)) or len(point) != 3:
            continue
        if not all(type(v) in (float, int) and math.isfinite(v) for v in point):
            continue
        if math.dist(point, matches[0]) <= 4:
            candidates.append(point)
    if len(candidates) != 1:
        return None
    return candidates[0], matches[0]


def slava_live_goal(icons, labels, position):
    """Use a locally verified meeting point when a landing has no video path.

    A label alone is enough only when already standing within interaction
    range. Otherwise require a matching floor marker, not its floating text.
    """
    pos = xyz(position)
    if pos is None:
        return None
    nearby = [p for p in slava_positions(labels) if math.dist(pos, p) <= 3.0]
    if len(nearby) == 1 and math.dist(pos, nearby[0]) <= 2.5:
        return pos
    match = slava_marker(icons, labels, pos)
    if match is None:
        return None
    marker, label = match
    if (math.dist(pos, marker) <= 40 and abs(pos[2] - marker[2]) <= 1.25
            and math.dist(marker, label) <= 2.5):
        return tuple(marker)
    return None


def slava_map_target(task, icons, labels, position, sync_state, frozen):
    if normalize(task) not in SLAVA_TASKS:
        return None
    match = slava_marker(icons, labels, position)
    if match is None:
        return None
    # Approach the same point used for the interaction radius. A floating
    # name label can be over a metre away from the floor marker.
    return walk_target(task, match[0], position, sync_state, frozen)


def slava_interaction_ready(task, icons, labels, position, route_goal=None, return_goal=None):
    """Conservative local readiness check, not a server interaction radius."""
    if normalize(task) not in SLAVA_TASKS or xyz(position) is None:
        return False
    if (normalize(task) == "вернуться к дяде славе" and xyz(return_goal) is not None
            and math.dist(position, return_goal) <= 1.0
            and sum(math.dist(position, p) <= 3.0 for p in slava_positions(labels)) == 1):
        return True
    if route_goal is not None:
        # A recorded standing point can substitute for the map icon, but
        # never for an actual nearby named NPC or the first quest.
        return (normalize(task) == APPROACH_TASK and xyz(route_goal) is not None
                and math.dist(position, route_goal) <= ARRIVAL
                and sum(math.dist(position, p) <= 3.0 for p in slava_positions(labels)) == 1)
    match = slava_marker(icons, labels, position)
    return match is not None and math.dist(position, match[0]) <= 1.0


def kiosk_marker(task, icons, pickups, position=None):
    """Match the kiosk pickup on this spawn even if the icon is above the floor."""
    if normalize(task) != KIOSK_TASK or (position is not None and xyz(position) is None):
        return None
    markers = [xyz(m.get("position")) for m in icons.values()
               if isinstance(m, dict) and m.get("type") == 85 and m.get("style") == 0]
    matches = []
    for pickup_id, pickup in pickups.items():
        if type(pickup_id) is not int or pickup_id < 0 or not isinstance(pickup, dict):
            continue
        if pickup.get("model_id") != 19132 or pickup.get("spawn_type") != 23:
            continue
        location = xyz(tuple(pickup.get(axis) for axis in ("x", "y", "z")))
        if location is None or (position is not None and
                (math.dist(position, location) > 40 or abs(position[2] - location[2]) > 4)):
            continue
        for marker in markers:
            if (marker and math.dist(marker[:2], location[:2]) <= 1.5
                    and abs(marker[2] - location[2]) <= 2):
                matches.append((pickup_id, marker, location))
                break
    return matches[0] if len(matches) == 1 else None
