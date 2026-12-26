"""Entrance to 24/7. The quest HUD and the server position can change in either order."""
import math
import time

from game_interaction import sync_standing
from story_drive import POINTS
from story_gps import point
from story_routes import DOOR_TOLERANCE, routes

SHOP_STAGES = {"drive_shop": "drive_shop", "medkit_buy": "drive_shop",
               "enter_shop": "enter_shop", "repair_buy": "enter_shop"}
# RakSAMP first-shop anchors. Pickups and item slots always come from this visit.
FIRST_DOOR = (2310.625, -1911.559448, 22.008751)
SECOND_DOOR = (2241.656494, -1796.442627, 21.763676)
MEDKIT_COUNTER = (1547.1553955, 414.3533325, 1001.0393066)
SHOP_EXIT = (1544.0500488, 416.29599, 1001.039978)
SHOP_EXITS = {"exit_shop", "exit_second_shop"}
ENTRY_WAIT = 10
EXIT_RETRY_DELAY = 1.2
# The row is highlighted locally. Only the Buy button sends a response.
REPAIR_SELECT_DELAY = 5.0
REPAIR_BUY_DELAY = 5.63
# The recorded list arrived after 1.37 s. Reopen only on a missing list.
REPAIR_LIST_TIMEOUT = 5.0
REPAIR_OPEN_LIMIT = 3
COUNTER_MODEL = 1314
COUNTER_RADIUS = 0.8
COUNTER_REACH = 1.5


def parking_marker(goal):
    stop = POINTS["first_shop"][-1]
    return (point(goal) is not None and math.dist(goal, stop) <= 12
            and abs(goal[2] - stop[2]) <= 3 and math.dist(goal, FIRST_DOOR) > 4)


def shop_parking(feed):
    """A door icon can coexist with the car's own parking pin."""
    parking = {p for p in feed.icons.values() if parking_marker(p)}
    return parking.pop() if len(parking) == 1 else None


def shop_marker(feed):
    """Prefer a unique door over the approach pin. Never follow a stale parking checkpoint."""
    doors = {p for p in feed.icons.values() if math.dist(p, FIRST_DOOR) <= 4
             and abs(p[2] - FIRST_DOOR[2]) <= 1.6}
    if doors:
        return doors.pop() if len(doors) == 1 else None
    parking = shop_parking(feed)
    if parking:
        return parking
    goal = feed.snapshot()["goal"]
    return None if parking_marker(goal) else goal


def cashier_marker(icons):
    """Match a single cashier marker and exclude the exit in the same interior."""
    matches = set()
    for row in (icons or {}).values():
        if not isinstance(row, dict) or row.get("type") != 85 or row.get("style") != 0:
            continue
        xyz = point(row.get("position"))
        if (xyz and math.dist(xyz, MEDKIT_COUNTER) <= 3 and math.dist(xyz, SHOP_EXIT) > 1.5
                and abs(xyz[2] - MEDKIT_COUNTER[2]) <= 1.5):
            matches.add(xyz)
    return matches.pop() if len(matches) == 1 else MEDKIT_COUNTER


def shop_object(api, *, leaving):
    """Resolve both ID and position from one unambiguous current pickup."""
    anchor, model, radius = (SHOP_EXIT, 19132, 2.0) if leaving else (MEDKIT_COUNTER, COUNTER_MODEL, COUNTER_RADIUS)
    return pickup_near(api, anchor, model, radius)


def pickup_near(api, anchor, model, radius):
    return _unique_pickup(api.getallpickups(), anchor, model, radius)


def _unique_pickup(pickups, anchor, model, radius):
    if not isinstance(pickups, dict):
        return None
    matches = []
    for key, row in pickups.items():
        if (type(key) is not int or key < 0 or not isinstance(row, dict)
                or row.get("pickup_id", key) != key
                or row.get("model_id") != model or row.get("spawn_type") != 23):
            continue
        xyz = point([row.get(axis) for axis in "xyz"])
        if xyz and math.dist(xyz, anchor) <= radius:
            matches.append((key, xyz))
    return matches[0] if len(matches) == 1 else None


def repair_counter(api):
    """Return the live counter, or the context button only at an empty counter."""
    pickups = api.getallpickups()
    if not isinstance(pickups, dict):
        return None
    match = _unique_pickup(pickups, MEDKIT_COUNTER, COUNTER_MODEL, COUNTER_RADIUS)
    if match is not None:
        return match
    # An empty stream is different from ambiguous or invalid nearby objects.
    # Never use the context button to resolve competing points.
    for row in pickups.values():
        if isinstance(row, dict):
            pos = point([row.get(axis) for axis in "xyz"])
            if pos and math.dist(pos, MEDKIT_COUNTER) <= COUNTER_REACH:
                return None
    return None, MEDKIT_COUNTER


def shop_pickup(api, pos, *, leaving=False):
    anchor, radius = (SHOP_EXIT, 2.9) if leaving else (MEDKIT_COUNTER, 1.5)
    if not point(pos) or math.dist(pos, anchor) > radius:
        return None
    match = shop_object(api, leaving=leaving)
    if match and math.dist(pos, match[1]) <= (0.9 if leaving else 1.5):
        return match[0]
    return None


def counter_pickup(api, pos):
    return shop_pickup(api, pos)


def at_cashier(api):
    pos = point(api.getbotposition())
    return (api.getbotinterior() == 1 and api.getbotsyncstate() == "onfoot"
            and pos is not None and math.dist(pos, MEDKIT_COUNTER) <= 3.0)


class ShopVisit:
    __slots__ = ("arrived", "door", "entrance", "entry_requested", "events",
                 "inside", "pin_visible", "progress_saved", "retried", "stepping_back")

    def __init__(self, entrance, *, position=None, goal=None):
        self.entrance = entrance
        self.door = tuple(routes()[entrance + ".walk"]["points"][-1])
        self.arrived = None
        self.inside = False
        self.pin_visible = False
        self.progress_saved = False
        self.retried = False
        self.entry_requested = False
        self.stepping_back = False
        self.events = []
        self._update_door(position, goal)

    def _update_door(self, position, goal):
        # GPS can replace the parking marker with the door after the car stops.
        if self.entrance != "drive_shop":
            return
        visible = (point(goal) is not None and math.dist(goal, FIRST_DOOR) <= 4
                   and abs(goal[2] - FIRST_DOOR[2]) <= 1.6)
        if self.pin_visible != visible:
            self.note("Получена метка двери 24/7" if visible else "Метка двери снята, жду переноса")
        if visible:
            if self.arrived is not None and (not self.pin_visible or
                                             (position and math.dist(position, goal) > DOOR_TOLERANCE)):
                self.arrived = None
                self.note("Метка двери уточнена после остановки")
            self.door = tuple(goal)
        elif (goal and self.arrived is None and position and math.dist(position, FIRST_DOOR) > 15
              and math.dist(position, goal) <= 15 and abs(position[2] - goal[2]) < 3):
            self.door = (*goal[:2], position[2])
        self.pin_visible = visible

    def note(self, message):
        if not self.events or self.events[-1] != message:
            self.events = (self.events + [message])[-5:]

    def prepare(self, api, stage, pos, *, goal=None, route=None):
        """Return a blocking status when no exterior movement is appropriate."""
        if pos is None:
            return "24/7 · жду координаты персонажа"
        entry = routes()["medkit_buy.walk"]["points"][0]
        if math.dist(pos, entry) < 12:
            if api.getbotinterior() == 0:
                return "24/7 · координаты магазина получены, жду смены интерьера"
            if not self.inside:
                if not sync_standing(api, entry, 12, inside=True):
                    return "24/7 · жду синхронизации в интерьере"
                self.inside = True
                self.note("Вход в 24/7 подтверждён, координаты в интерьере отправлены")
            if stage == self.entrance:
                return "24/7 · внутри магазина, жду задание на покупку"
            return None
        if self.inside:
            return "24/7 · персонаж покинул зону прилавка, жду позицию в магазине"
        if api.getbotinterior() != 0:
            return "24/7 · интерьер изменился, жду координаты магазина"
        self._update_door(pos, goal)
        # In the capture the pin disappears 2.003 s before the interior arrives.
        # Stop a retreat if the game accepted the door, but let the final
        # inward step reach the marker even on the second approach.
        can_retry = self.pin_visible and not self.progress_saved and stage == self.entrance
        if self.stepping_back and math.dist(pos, self.door) >= 2.5:
            self.stepping_back = False
        if self.stepping_back and not can_retry:
            return "24/7 · повторный подход остановлен, жду переноса в магазин"
        if (can_retry and not self.retried and self.arrived is not None
                and time.monotonic() - self.arrived >= ENTRY_WAIT
                and math.dist(pos, self.door) <= DOOR_TOLERANCE
                and api.getbottargetposition() is None and route is not None
                and route.repeat_door_approach(pos)):
            self.retried = True
            self.stepping_back = True
            self.arrived = None
            self.note("Метка остаётся у двери, повторяю подход один раз")
        return None

    def stand(self, api, *, stage=None, current=None):
        """Allow automatic transfers first. Only the second store also has an entry pickup."""
        pos = point(api.getbotposition())
        if not pos or api.getbotinterior() != 0 or api.getbottargetposition() is not None:
            return "24/7 · жду остановки на входе"
        if math.dist(pos, self.door) > DOOR_TOLERANCE:
            return "24/7 · персонаж ещё не на точке входа"
        now = time.monotonic()
        if self.arrived is None:
            if not sync_standing(api, self.door, DOOR_TOLERANCE, inside=False):
                return "24/7 · жду синхронизации у входа"
            self.arrived = now
            self.note("Персонаж у метки входа в 24/7, координаты отправлены")
        elapsed = now - self.arrived
        if (stage == self.entrance == "enter_shop" and not self.entry_requested
                and not self.progress_saved and elapsed >= EXIT_RETRY_DELAY):
            entry = pickup_near(api, SECOND_DOOR, 19132, 2)
            if (entry and math.dist(pos, SECOND_DOOR) <= 2
                    and current is not None and current() and api.getbotinterior() == 0
                    and api.getbotsyncstate() == "onfoot" and api.getbottargetposition() is None
                    and pickup_near(api, SECOND_DOOR, 19132, 2) == entry):
                if math.dist(pos, entry[1]) > 1.5:
                    self.door = entry[1]
                    self.arrived = None
                    self.note("Второй 24/7 · уточняю подход к активной двери")
                    return self.events[-1]
                self.entry_requested = True
                accepted = api.SendPickup(entry[0])
                self.note(f"Второй 24/7 · точка входа {entry[0]} · "
                          + ("запрос отклонён" if accepted is False else "запрос отправлен"))
                return self.events[-1]
        if elapsed >= ENTRY_WAIT:
            reason = ("прогресс сохранён" if self.progress_saved else
                      "метка входа отсутствует" if not self.pin_visible else "метка входа активна")
            return f"24/7 · вход не подтверждён за {int(elapsed)} с · {reason} · жду переноса в магазин"
        return "24/7 · стою у метки, жду переноса в магазин"

    def snapshot(self):
        return {"target": self.door, "inside": self.inside, "events": self.events}
