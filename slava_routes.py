"""Local footpaths to Дядя Слава, sampled from the player's XYZ display.

The first sample identifies a spawn. The last is where the player stood to
talk, not an estimate of the actor's centre. Numbers here are local route
numbers, never server spawn IDs. Only the worker loop calls SpawnApproach.
"""
import math
import time
from dataclasses import dataclass, replace

from stations import station_at
from story_gps import point, route_snapshot

APPROACH_TASK = "подойти к дяде славе"
ARRIVAL = 0.35
STALL_SECONDS = 3.0
MAX_RETRIES = 2
# Local, not the 500 m station reporting radius. No collision map is available.
SPAWN_JOIN_RADIUS = 50.0
JOIN_HEIGHT = 1.25
MAX_REPLANS = 2


@dataclass(frozen=True)
class SpawnRoute:
    number: int
    clip: str
    spawn: tuple
    steps: tuple
    heading: float | None = None

    @property
    def goal(self):
        return self.steps[-1]


ROUTES = (
    SpawnRoute(1, "1000163725.mp4", (-2161.70, 1557.38, 9.88), (
        (-2163.63, 1556.77, 9.88), (-2167.06, 1554.20, 9.88),
        (-2169.74, 1549.92, 9.88),
    )),
    SpawnRoute(2, "1000163728.mp4", (1802.24, 2524.31, 14.65), (
        (1799.39, 2523.77, 14.53), (1796.92, 2524.95, 14.53),
        (1794.22, 2528.62, 14.54),
    )),
    SpawnRoute(3, "1000163729.mp4", (-2425.60, 190.88, 26.13), (
        (-2427.02, 188.27, 26.13),
    )),
    SpawnRoute(4, "1000164969.mp4", (2742.06, -2445.18, 21.81), (
        (2745.11, -2444.08, 21.81), (2749.15, -2442.04, 21.81),
    )),
    # Waterfront. Descend alongside the railing, round its end, cross the
    # path and climb the open steps to the left of the raised tree bed.
    SpawnRoute(5, "1000163732.mp4", (-2675.29, 2006.03, 11.24), (
        (-2676.73, 2005.72, 11.24), (-2679.50, 2006.31, 10.46),
        (-2680.66, 2006.70, 10.46), (-2683.79, 2006.67, 10.06),
        (-2684.80, 2006.46, 9.66), (-2685.32, 2005.54, 9.66),
        (-2684.10, 2003.90, 9.56), (-2683.75, 2002.80, 9.56),
        (-2683.10, 1999.61, 9.75), (-2683.17, 1998.78, 9.98),
        (-2683.75, 1994.56, 9.99), (-2684.01, 1990.25, 9.99),
        (-2683.76, 1988.46, 9.99),
    )),
    SpawnRoute(6, "1000163734.mp4", (843.84, 793.86, 13.41), (
        (839.33, 795.32, 13.32), (835.22, 796.57, 13.25),
        (833.15, 797.21, 13.21),
    )),
)


# The beginning of the long recording shows another landing point at spawn 3.
ALTERNATE_SPAWN = SpawnRoute(3, "1000164969.mp4", (-2432.52, 191.57, 26.13), (
    (-2428.60, 188.70, 26.13),
))


# Existing characters meet Slava before the training HUD appears. Keep the
# original training routes intact and share their recorded intermediate steps.
REG_ROUTES = (
    replace(ROUTES[0], steps=(*ROUTES[0].steps[:-1], (-2169.75, 1549.91, 9.88)), heading=158.48),
    replace(ROUTES[1], steps=(*ROUTES[1].steps[:-1], (1795.52, 2526.45, 14.54), ROUTES[1].goal),
            heading=36.86),
    replace(ROUTES[2], steps=((-2427.05, 188.30, 26.13),), heading=93.91),
    SpawnRoute(4, "1000163730.mp4", (2742.67, -2445.37, 21.81), (
        (2744.92, -2444.47, 21.81), (2747.75, -2443.20, 21.81),
        (2749.16, -2442.65, 21.81),
    ), heading=263.38),
    # At the waterfront the player takes one more step after the stairs,
    # turns and presses the interaction button beside the table (00:08.6).
    replace(ROUTES[4], steps=(*ROUTES[4].steps, (-2684.33, 1989.00, 9.99)), heading=78.90),
    replace(ROUTES[5], heading=63.13),
)


def segment_projection(p, start, end):
    delta = [b - a for a, b in zip(start, end)]
    projection = sum((x - a) * d for x, a, d in zip(p, start, delta))
    length_squared = sum(d * d for d in delta)
    fraction = max(0.0, min(1.0, projection / length_squared)) if length_squared else 0.0
    return tuple(a + fraction * d for a, d in zip(start, delta))


def segment_distance(p, start, end):
    return math.dist(p, segment_projection(p, start, end))


def locate(position, *, routes=ROUTES):
    """Match one local path in 3D, including a late task midway along it."""
    pos = point(position)
    if pos is None:
        return None
    if math.dist(pos, ALTERNATE_SPAWN.spawn) < 2.0:
        return ALTERNATE_SPAWN, 0
    matches = []
    for route in routes:
        distance = math.dist(pos, route.spawn)
        if distance > 30:
            continue
        legs = zip((route.spawn,) + route.steps, route.steps)
        gap, index = min((segment_distance(pos, a, b), i) for i, (a, b) in enumerate(legs))
        if gap <= 1.5:
            matches.append((route, index))
        elif distance <= 5 and abs(pos[2] - route.spawn[2]) <= 1.25:
            matches.append((route, 0))
    return matches[0] if len(matches) == 1 else None


def _waterfront_legs(pos, legs):
    """Off-path joins must stay on the correct side/level of the stairs."""
    if pos[2] >= 10.8:
        # Start on the upper promenade; walk around the railing.
        return legs[:1]
    if pos[2] <= 10.15:
        # On the lower path, don't walk back across the railing to the upper
        # landing; at the terrace end, approach along the open walkway.
        return legs[6:10] if pos[1] >= 2000 else legs[9:]
    # A landing at an intermediate height is only known near the stairs.
    return [leg for leg in legs[1:6] if segment_distance(pos, leg[1], leg[2]) <= 1.5]


def _join(pos, route, index, projection):
    """Keep the recorded suffix and add a local connector from the real XYZ."""
    if math.dist(pos, projection) <= ARRIVAL:
        steps = route.steps[index:]
    elif math.dist(projection, route.steps[index]) <= ARRIVAL:
        steps = route.steps[index:]
    else:
        steps = (projection, *route.steps[index:])
    return replace(route, spawn=pos, steps=steps), 0


def locate_reg(position):
    """Join any supported local station landing to its recorded footpath.

    Actual coordinates select the closest compatible leg, not a single spawn
    XYZ or the nearest NPC across different levels of the map.
    """
    pos = point(position)
    if pos is None:
        return None
    if math.dist(pos, ALTERNATE_SPAWN.spawn) < 2.0:
        return ALTERNATE_SPAWN, 0
    station = station_at(pos, radius=SPAWN_JOIN_RADIUS)
    if station is None:
        return None
    route = next((r for r in REG_ROUTES if station_at(r.spawn, radius=15) == station), None)
    if route is None:
        return None
    legs = [(i, a, b) for i, (a, b) in enumerate(zip((route.spawn,) + route.steps, route.steps))]

    def closest(candidates, height):
        matches = []
        for i, a, b in candidates:
            projection = segment_projection(pos, a, b)
            if abs(pos[2] - projection[2]) <= height:
                matches.append((math.dist(pos, projection), i, projection))
        return min(matches) if matches else None

    # Preserve the measured route if already walking along it. Tighter
    # vertical tolerance here prevents confusing adjacent waterfront levels.
    recorded = closest(legs, 0.4 if route.number == 5 else JOIN_HEIGHT)
    if recorded and recorded[0] <= 1.5:
        return route, recorded[1]

    candidates = _waterfront_legs(pos, legs) if route.number == 5 else legs
    joined = closest(candidates, 0.65 if route.number == 5 else JOIN_HEIGHT)
    if joined is None:
        return None
    gap, index, projection = joined
    if gap > SPAWN_JOIN_RADIUS:
        return None
    return _join(pos, route, index, projection)


def station_spawn_choice(options):
    """The client spawnLocation interface identifies option 1 as Вокзал."""
    offered = [v for v in (options or []) if type(v) is int and v >= 0]
    return 1 if 1 in offered else next(iter(offered), None)


class SpawnApproach:
    """One movement at a time. Never cancel a manual or another stage's move."""

    def __init__(self, clock=time.monotonic, *, slava_reg=False):
        self.clock = clock
        self.slava_reg = slava_reg
        self.locate = locate_reg if slava_reg else locate
        self._reset(None)

    def _reset(self, spawn):
        self.spawn = spawn
        self.route = None
        self.index = 0
        self.move_id = None
        self.retries = 0
        self.replans = 0
        self.interactions = 0
        self.retry_at = 0.0
        self.manual = self.failed = False
        self.ready = False
        self.allow_fallback = False
        self.status = None

    @property
    def arrived(self):
        return self.route is not None and self.index == len(self.route.steps)

    @property
    def goal(self):
        return self.route.goal if self.arrived else None

    def snapshot(self, position):
        if self.route is not None:
            return route_snapshot("spawn.walk", self.route.steps, self.index, self.route.goal, position)

    def transferred(self, position):
        """A new landing can also be at the same station after a cutscene."""
        route = self.route
        if route is None or point(position) is None:
            return False
        if self.slava_reg:
            index = self.index
            if index >= len(route.steps):
                return math.dist(position, route.goal) > 1.5
            start = route.steps[index - 1] if index else route.spawn
            # A correction on a long connector is not a new spawn. A large
            # relocation off it is, even if the new landing is not yet known.
            return segment_distance(position, start, route.steps[index]) > 12
        return math.dist(position, route.goal) > 30 and self.locate(position) is not None

    def _stop(self, api):
        if self.move_id is not None:
            api.StopMoveToCoord(movement_id=self.move_id)
            self.move_id = None

    @property
    def prefix(self):
        if not self.route:
            return ""
        if self.slava_reg:
            name = station_at(self.route.spawn, radius=SPAWN_JOIN_RADIUS)
            return f"{name or 'Метка NPC'} · "
        return f"Спавн {self.route.number} · "

    def _report(self, message):
        self.status = self.prefix + message

    def _retry(self, api, reason, now):
        self._stop(api)
        if self.retries >= MAX_RETRIES:
            self.failed = True
            self._report(f"Точка {self.index+1} · {reason}, маршрут остановлен")
            return
        self.retries += 1
        self.retry_at = now + 0.6
        self._report(f"Точка {self.index+1} · {reason}, повтор {self.retries}/{MAX_RETRIES}")

    def tick(self, api, *, spawn, enabled, manual=False, pause=None, live_goal=None):
        """Return a trace line only on status changes. Called outside the worker lock."""
        previous = self.status
        self.ready = False
        self.allow_fallback = False
        try:
            if spawn != self.spawn or not enabled:
                self._stop(api)
                self._reset(spawn)
            if enabled:
                self.manual |= manual
                self._advance(api, pause, live_goal)
        except Exception as exc:
            self.failed = True
            self._report("Ошибка подбега к Дяде Славе · " + type(exc).__name__)
        return self.status if self.status != previous else None

    def _match(self, pos, live_goal):
        match = self.locate(pos)
        if match:
            return match
        return self._live_match(pos, live_goal)

    def _live_match(self, pos, live_goal):
        goal = point(live_goal)
        if not self.slava_reg or goal is None:
            return None
        # At the waterfront a direct line is not a verified stairs route.
        if (station_at(pos, radius=SPAWN_JOIN_RADIUS) == "Нижегородск"
                and math.dist(pos, goal) > ARRIVAL):
            return None
        if math.dist(pos, goal) <= 40 and abs(pos[2] - goal[2]) <= JOIN_HEIGHT:
            return SpawnRoute(0, "server NPC + marker", pos, (goal,)), 0
        return None

    def _replan(self, api, reason, match):
        self._stop(api)
        if self.replans >= MAX_REPLANS:
            self.failed = True
            self._report(reason + " · маршрут остановлен")
            return
        self.replans += 1
        self.retries = 0
        self.retry_at = 0.0
        if match is None:
            self.route, self.index = None, 0
            self._report(reason + " · жду новые координаты и метку NPC")
        else:
            self.route, self.index = match
            self._report(reason + f" · новый путь {self.replans}/{MAX_REPLANS}")

    def _advance(self, api, pause, live_goal):
        if self.failed or self.manual:
            self._stop(api)
            if self.manual:
                self._report("Ручное управление")
            return
        pos = point(api.getbotposition())
        if pos is None or api.getbotinterior() != 0:
            self._stop(api)
            self._report("Жду координаты на улице")
            return
        if pause or api.getbotsyncstate() != "onfoot":
            self._stop(api)
            self._report(pause or "Жду выхода из транспорта")
            return
        if self.route is None:
            match = self._match(pos, live_goal)
            if not match:
                self.allow_fallback = not self.slava_reg
                self.status = ("Нет известного пути · жду метку и надпись Дяди Славы"
                               if self.slava_reg else None)
                return
            self.route, self.index = match
        if self.arrived:
            # The worker refreshes nearby labels on the arrival tick. Only
            # expose readiness on the next tick, after a fresh position check.
            self.ready = math.dist(pos, self.goal) <= ARRIVAL
            if self.slava_reg and not self.ready:
                self._replan(api, "Персонаж отошёл от точки", self._match(pos, live_goal))
            elif (self.slava_reg and self.ready and point(live_goal) is not None
                  and math.dist(pos, live_goal) > ARRIVAL
                  and (match := self._live_match(pos, live_goal)) is not None):
                # The actual NPC has moved relative to the old recording.
                self.ready = False
                self._replan(api, "Уточняю место встречи по метке NPC", match)
            else:
                self._report("Точка у Дяди Славы достигнута" if self.ready
                             else "Персонаж отошёл от точки у Дяди Славы")
            return

        now = self.clock()
        target = self.route.steps[self.index]
        dist = math.dist(pos, target)
        start = self.route.steps[self.index - 1] if self.index else self.route.spawn
        if segment_distance(pos, start, target) > 5.0 or abs(pos[2] - target[2]) > 2.0:
            if self.slava_reg:
                self._replan(api, "Персонаж вне маршрута", self._match(pos, live_goal))
            else:
                self._stop(api)
                self.failed = True
                self._report("Персонаж вне маршрута, движение остановлено")
            return
        active = api.getbottargetposition()
        if active is not None:
            if self.move_id is None or point(active) is None or math.dist(active, target) > 0.1:
                self.move_id = None
                self._report("Жду окончания другого движения")
            elif dist < self.best_distance - 0.1:
                self.best_distance, self.progress_at = dist, now
            elif now - self.progress_at >= STALL_SECONDS:
                self._retry(api, "нет движения", now)
            return
        if dist <= ARRIVAL:
            self.move_id = None
            self.index += 1
            self.retries = 0
            self.retry_at = 0.0
            if self.arrived:
                self._report("Точка у Дяди Славы достигнута")
                return
            target = self.route.steps[self.index]
            dist = math.dist(pos, target)
        elif self.move_id is not None:
            self.move_id = None
            self._retry(api, "движение прервано", now)
            return
        if now < self.retry_at:
            return

        # PyRakBR has one on-foot mode. With the worker's 0.2 s scheduler
        # a 0.82 m step gives about 4.1 m/s on a straight stretch.
        movement = api.MoveToCoord(
            *target, mode="walk", movement_keys_mode="always",
            movement_direction_control=(True, True, 0), coord_delay=0.82,
            accel_time=0.25, brake_time=0.18, completion_distance=0.1,
            stop_on_dialog=True, randomization=0,
        )
        if type(movement) is not int or movement <= 0:
            self._retry(api, "движок отклонил движение", now)
            return
        self.move_id = movement
        self.best_distance, self.progress_at = dist, now
        self._report(f"Бегу к Дяде Славе · точка {self.index+1}/{len(self.route.steps)}")
