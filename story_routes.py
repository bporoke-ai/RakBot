"""Replay nearby segments from the three Slava recordings, one server task at a time."""
import json
import math
import time
from functools import lru_cache
from pathlib import Path

from game_interaction import sync_standing
from slava_routes import segment_projection
from story_gps import point

# Reach the shop threshold before waiting for a transfer.
DOOR_TOLERANCE = 0.10
ENTRY_LEGS = {"drive_shop.walk", "enter_shop.walk", "enter_mine.walk"}
# A phone call may leave the exit caption up throughout the walk to the car.
RETURN_WALKS = {"exit_shop": "drive_style", "exit_second_shop": "enter_second_car",
                "exit_mine": "enter_return_car"}
EXIT_LEGS = {stage + ".walk" for stage in RETURN_WALKS}
INDOOR_LEGS = EXIT_LEGS | {"medkit_buy.walk", "repair_buy.walk", "uniform.walk",
                            "dig.walk", "deliver_ore.walk", "quit_mine.walk"}


def _subdivide(leg):
    """Split long RakSAMP segments without rounding or skipping their endpoints."""
    points, times = leg["points"], leg["pcap_seconds"]
    steps, seconds = [points[0]], [times[0]]
    for i, (start, end) in enumerate(zip(points, points[1:])):
        count = math.ceil(math.dist(start, end) / leg["max_step"])
        for j in range(1, count):
            fraction = j / count
            steps.append([a + (b - a) * fraction for a, b in zip(start, end)])
            seconds.append(times[i] + (times[i + 1] - times[i]) * fraction)
        steps.append(end)
        seconds.append(times[i + 1])
    leg["points"], leg["pcap_seconds"] = steps, seconds


@lru_cache(maxsize=1)
def routes():
    legs = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
    for leg in legs.values():
        if "max_step" in leg:
            _subdivide(leg)
    return legs


def join_index(pos, points, vehicle, door=False):
    """Join a local segment facing forward. Reject other floors and distant paths."""
    limit = 12 if vehicle else 4
    height = 3 if vehicle else 1.6
    best = None
    for i, (a, b) in enumerate(zip(points, points[1:])):
        # Only project onto local segments, even on a long drive.
        if math.dist(pos, a) > limit + 10:
            continue
        closest = segment_projection(pos, a, b)
        gap = math.dist(pos, closest)
        if gap > limit or abs(pos[2] - closest[2]) > height:
            continue
        # Keep the start of the segment if joining from the side. When
        # already on the line, take the next sample without walking back.
        forward = math.dist(a, closest) > (0.1 if door else 0.35)
        index = i + int(forward and (gap < 1 or math.dist(pos, b) < math.dist(pos, a)))
        if best is None or gap < best[0]:
            best = gap, index
    if best is not None:
        return best[1]
    if door and math.dist(pos, points[-1]) <= 15 and abs(pos[2] - points[-1][2]) <= height:
        if math.dist(pos, points[-1]) == min(math.dist(pos, p) for p in points):
            return len(points) - 1
    return None


class RecordedRoute:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.key = None
        self.move_id = None
        self.index = 0
        self.failed = False
        self.transferred = False
        self.finish = None
        self.status = None
        self.retries = 0
        self.goal = None
        self.awaiting_task = None
        self.parking = None

    def _stop_owned(self, api, movement):
        if movement is not None:
            api.StopMoveToCoord(movement_id=movement)
            if self.move_id == movement:
                self.move_id = None

    def stop(self, api):
        self._stop_owned(api, self.move_id)

    def on_transfer(self, api, *, position=None, interior=None):
        """Cancel the old door step before the next movement update in the new world."""
        movement = self.move_id
        entering = self.key in ENTRY_LEGS
        if not (entering or self.key in EXIT_LEGS) or (movement is None and self.finish != "door"):
            return
        # Door steps are at most 15 m. A local correction is not a transfer.
        changed = type(interior) is int and (interior > 0 if entering else interior == 0)
        target = self.requested if movement is not None else routes()[self.key]["points"][-1]
        if changed or (position is not None and math.dist(position, target) > 15):
            self.transferred = True
            self.finish = None
            self._stop_owned(api, movement)

    def sync_marker(self, api):
        """Report a recorded stop before the normal interaction at the marker."""
        if self.transferred or self.finish not in ("door", "interact"):
            return False
        target = routes()[self.key]["points"][-1]
        return sync_standing(api, target, 0.45, inside=self.key in INDOOR_LEGS)

    def fail(self, api, reason):
        self.failed = True
        self.status = "Маршрут · " + reason
        self.stop(api)
        return True

    def repeat_door_approach(self, position):
        """Walk back beyond the curb, then follow the same samples to the door."""
        if self.key != "drive_shop.walk" or self.finish != "door" or self.failed or self.move_id is not None:
            return False
        points = routes()[self.key]["points"]
        for index in range(len(points) - 2, -1, -1):
            if 2.5 <= math.dist(position, points[index]) <= 5:
                self.index = index
                self.finish = None
                return True
        return False

    def snapshot(self, position):
        if self.goal is None or self.index is None or self.transferred:
            return None
        path = routes()[self.key]["points"]
        total = len(path)
        current = min(self.index, total - 1)
        target = self.goal if current == total - 1 else path[current]
        pos = point(position)
        left = None
        if pos:
            # Include bends in the remaining distance, including a moved door pin.
            tail = [pos, *path[current:-1], self.goal]
            left = round(sum(math.dist(a, b) for a, b in zip(tail, tail[1:])), 1)
        return {"leg": self.key, "index": current + 1, "total": total,
                "target": target, "goal": self.goal, "remaining": left}

    def tick(self, api, stage, ready, car, *, hired=False, door_target=None, parking_target=None, gps=None):
        """Return True while the recording owns movement or its arrival action.

        A pause preserves the cursor. A new task or change of transport selects
        a new leg. Never pick another nearest point mid-route, even on a loop.
        """
        sync = api.getbotsyncstate()
        mode = {"onfoot": "walk", "vehicle": "vehicle", "driver": "vehicle",
                "invehicle": "vehicle"}.get(sync)
        name = "dig" if stage == "uniform" and hired else stage
        interior = api.getbotinterior()
        returning = mode == "walk" and stage in RETURN_WALKS and interior == 0
        self.awaiting_task = None
        if returning:
            name = RETURN_WALKS[stage]
            self.awaiting_task = "У машины · жду задания сесть за руль"
        elif mode == "walk" and stage == "leave_fuel":
            self.stop(api)
            self.finish = self.goal = None
            self.status = "АЗС · жду окончания звонка и задания купить канистру"
            return True
        elif mode == "walk" and stage == "enter_style_car":
            name = "drive_style"
        key = f"{name}.{mode}"
        # The HUD can show the mine while the driver is still on the ramp.
        # Finish the turn in order, keeping the original movement and cursor.
        if (key == "drive_mine.vehicle" and self.key == "drive_arzamas.vehicle"
                and self.index is not None and not self.finish and not self.failed):
            key = self.key
        if key != self.key:
            self.stop(api)
            self.key = key
            self.index = None
            self.failed = False
            self.transferred = False
            self.finish = self.status = self.goal = self.parking = None
            self.retries = 0
        leg = routes().get(key)
        if not leg:
            return False
        if not ready:
            self.stop(api)
            return False
        if (type(interior) is not int or interior < 0 or (interior > 0) != (key in INDOOR_LEGS)):
            self.stop(api)
            self.status = "Маршрут · жду подтверждения интерьера и позиции"
            return True
        if self.failed:
            return True
        if self.transferred:
            self.status = "Маршрут · переход начался, жду смены задания"
            return True

        vehicle = mode == "vehicle"
        if vehicle:
            door_target = None
            seat = api.getbotvehicle()
            if (not car or not isinstance(seat, dict) or seat.get("seat_id") != 0
                    or seat.get("vehicle_id") != car[0]):
                self.stop(api)
                self.status = "Маршрут · жду водителя сюжетной машины"
                return True

        pos = point(api.getbotposition())
        points = leg["points"]
        if key in ("drive_shop.vehicle", "drive_style.vehicle"):
            # Keep the parking target when its icon changes to the shop door.
            # At the garage the preceding command can still have an ID on
            # the tick when the engine has already reached its target.
            if (pos and parking_target and math.dist(pos, points[-1]) <= 15
                    and math.dist(pos, parking_target) <= 15
                    and abs(pos[2] - parking_target[2]) <= 3
                    and (key == "drive_shop.vehicle" or api.getbottargetposition() is None)):
                self.parking = parking_target
            if self.parking is not None:
                points = points[:-1] + [self.parking]
                if self.finish and pos and math.dist(pos, self.parking) > 0.8:
                    self.index, self.finish = len(points) - 1, None
        if door_target is not None:
            points = points[:-1] + [door_target]
            if self.finish and pos and math.dist(pos, door_target) > DOOR_TOLERANCE:
                self.index = len(points) - 1
                self.finish = None
        if not pos:
            self.stop(api)
            self.status = "Маршрут · жду координаты"
            return True
        if self.finish:
            if self.awaiting_task:
                self.status = self.awaiting_task
                return True
            # Door/vehicle transitions can arrive before the next task.
            if math.dist(pos, points[-1]) > (2 if vehicle else 1):
                return False
            return self.finish != "handoff"

        if self.index is None:
            # Let a short fallback GPS step finish. Do not interrupt it or
            # replace a valid recorded road just because a far pin appeared.
            if gps is not None and gps.owned and api.getbottargetposition() is not None:
                return False
            self.index = join_index(pos, points, vehicle, door_target is not None)
            if self.index is None:
                if self.awaiting_task or key in EXIT_LEGS:
                    self.status = "Маршрут · жду координаты после выхода"
                    return True
                return False
            if gps is not None:
                gps.stop(api)
        self.goal = points[-1]
        if self.move_id is not None:
            distance = math.dist(pos, self.requested)
            if distance < self.best - 0.1:
                self.best, self.progress = distance, self.clock()
            if self.clock() - self.progress > 6:
                return self.fail(api, "нет движения к точке " + str(self.index + 1))
            if api.getbottargetposition() is not None:
                return True
            self.move_id = None
            # The quest marker may update while walking towards the recorded door.
            # Check completion against the original command before realigning.
            if distance > self.tolerance:
                # A short correction or a closed dialog can interrupt the
                # command. Retry this point once without moving the cursor.
                if self.retries or distance > (12 if vehicle else 4):
                    return self.fail(api, "движение прервано на точке " + str(self.index + 1))
                self.retries += 1
        if api.getbottargetposition() is not None:
            self.status = "Маршрут · жду завершения текущего движения"
            return True

        approach = door_target is not None
        while self.index < len(points):
            target = points[self.index]
            distance = math.dist(pos, target)
            final = self.index == len(points) - 1
            last_step = approach and final
            tolerance = 1.1 if vehicle else 0.45
            if final:
                tolerance = 0.18
            if approach:
                tolerance = DOOR_TOLERANCE
            if distance > tolerance:
                break
            self.index += 1
            self.retries = 0
        if self.index == len(points):
            self.finish = leg["finish"]
            self.arrived_at = self.clock()
            self.status = self.awaiting_task or "Маршрут · прибыл, жду действие игры"
            return self.awaiting_task is not None or self.finish != "handoff"
        if (distance > (20 if vehicle else 15 if last_step else 5) or abs(pos[2] - target[2]) > (3.5 if vehicle else 1.8)):
            return self.fail(api, "отклонение от пути, движение остановлено")

        self.requested = target
        self.tolerance = tolerance
        self.best, self.progress = distance, self.clock()
        options = {}
        if approach and key == "drive_shop.walk":
            # 200 ms per movement step. Slow down on the curb and at the door.
            options["movement_direction_control"] = (True, True, 0)
            delay = 0.32 if self.index >= len(points) - 2 else 0.6
        else:
            # MoveToCoord measures metres per 200 ms sync tick. Derive a local
            # pace from adjacent samples and cap it at the client's normal pace.
            delay = 1.1 if vehicle else 0.5
            if self.index > 0 and not last_step:
                times = leg["pcap_seconds"]
                dt = times[self.index] - times[self.index - 1]
                if dt > 0:
                    step = 0.2 * math.dist(points[self.index - 1], target) / dt
                    delay = max(0.6, min(step, 5.0)) if vehicle else max(0.28, min(step, 0.82))
        completion = 0.4 if vehicle else 0.18
        if approach or final:
            completion = 0.05 if approach else 0.1
        self.move_id = api.MoveToCoord(*target, mode=mode, randomization=0,
                                       coord_delay=delay,
                                       accel_time=0.25, brake_time=0.12,
                                       completion_distance=completion,
                                       stop_on_dialog=True, **options)
        if type(self.move_id) is not int:
            self.move_id = None
            return self.fail(api, "движок отклонил движение")
        kind = "за рулём" if vehicle else "пешком"
        self.status = f"Маршрут · {kind} · точка {self.index + 1}/{len(points)}"
        if self.retries:
            self.status += " · повтор"
        return True
