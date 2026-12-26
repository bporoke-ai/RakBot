"""Vehicle tracks from raksamp and the recorded drive from the station to the mine.

FirstShopDrive and StylingDrive start at their own parking bay. PathFollower
joins later roads by projection. A gap between tracks is a server transfer,
never a movement command. StoryMenus owns the actual phone conversations.
"""
import json
import math
import time
from pathlib import Path

from slava_routes import segment_distance
from story_gps import DRIVE_PATHS, point, route_snapshot
from story_guard import task_key
from story_routes import recorded_motion
from story_styling import GARAGE


def _load_tracks():
    """Keep XYZ separate from the video time and keys for each incoming leg."""
    points, seconds, keys = {}, {}, {}
    with Path(__file__).with_suffix(".json").open(encoding="utf-8") as source:
        for key, path in json.load(source).items():
            if key in ("arzamas", "mine_road", "home_road"):
                points[key] = tuple((x, y, z) for x, y, z, _, _ in path)
                seconds[key] = tuple(row[3] for row in path)
                keys[key] = tuple(row[4] for row in path)
            else:
                points[key] = tuple(map(tuple, path))
    return points, seconds, keys


POINTS, VIDEO_SECONDS, DRIVE_KEYS = _load_tracks()
CALL_GATE_INDEX = 21
# Screen_Recording_20261220_194257.mp4. Only the server can advance a quest.
DEPARTURE_LIMIT = VIDEO_SECONDS["arzamas"].index(378.55) + 1
MINE_CALL_INDEX = VIDEO_SECONDS["arzamas"].index(394.55)
MAX_RETRIES_WITHOUT_PROGRESS = 2
RETRY_ROAD_DISTANCE = 3.0
JOIN_DISTANCE = 8.0
STALL_SECONDS = 6
RETRY_INTERVAL = STALL_SECONDS / (MAX_RETRIES_WITHOUT_PROGRESS + 1)
# Car sync from 22 December. The bridge has a continuous fallback road.
RIDE_STOPS = {
    "mine_road": POINTS["mine_road"].index((2754.10, -1204.45, 32.79)),
    "home_road": len(POINTS["home_road"]) - 1,
}
LANDINGS = {
    "mine_road": ("mine_road", POINTS["mine_road"].index((2433.94, 1704.54, 13.08))),
    "home_road": ("home_park", 0),
}
STOP_SECONDS = 1.0
BRIDGE_WAIT = 2.0
LANDING_SECONDS = 3.0
# The task can change as the car crosses the pin during the last braking legs.
MINE_BRAKE_INDEX = POINTS["mine_road"].index((2394.70, 1665.45, 12.93))
INITIAL = {"first_shop", "styling"}
PRECISE = {"fuel", "pull_out", "mine_road", "home_park"}
NAMES = {
    "first_shop": "24/7", "styling": "Стайлинг", "fuel": "АЗС",
    "pull_out": "Отъезд от АЗС", "arzamas": "К развязке Арзамаса",
    "mine_road": "К шахте",
    "home_road": "К Славе", "home_park": "Парковка у Славы",
}


def ride_offer(data, now):
    """Only the live ordinary notification, with no price or extra fields."""
    if (not isinstance(data, dict) or set(data) != {"o", "t", "i", "d", "s", "k", "b"}
            or task_key(data["i"]) != "хочешь пропустить поездку?"
            or task_key(data["k"]) != "да"
            or not all(type(data[k]) is int for k in ("o", "t", "s", "b", "d"))
            or data["o"] != 1 or not 1 <= data["d"] <= 60
            or (data["t"], data["s"], data["b"]) != (5, 71, 0)):
        return None
    return now + min(10, data["d"]), data["s"], data["b"]


def join_point(pos, path):
    """Project onto a nearby leg, never cut across bends to the destination."""
    best = (math.inf, 0)
    for i, (a, b) in enumerate(zip(path, path[1:]), 1):
        v = tuple(y - x for x, y in zip(a, b))
        length2 = sum(x*x for x in v)
        ratio = sum((p - x)*d for p, x, d in zip(pos, a, v)) / (length2 or 1)
        projection = tuple(x + min(1, max(0, ratio))*d for x, d in zip(a, v))
        best = min(best, (math.dist(pos, projection), i if ratio >= 0 else i-1))
    return best


def nearby_goal(icons, key):
    """GPSFeed contains only current type 85/style 0 pins. Preserve road height."""
    anchor = POINTS[key][-1]
    matches = [p for p in icons.values() if point(p) and math.dist(p, anchor) <= 2]
    if len(matches) == 1:
        return (*matches[0][:2], anchor[2])


def reachable(pos, target):
    return math.dist(pos, target) <= 36 and abs(pos[2] - target[2]) <= 4


class SlavaDrive:
    __slots__ = ("best", "clock", "failed", "finish", "goal", "index", "key",
                 "last_rejoin", "mine_landed", "motion", "move_id", "origin",
                 "parking_target", "progress", "requested", "requested_at",
                 "retries", "ride_done", "sent_checkpoints", "stage", "status",
                 "still_pos", "still_since", "tolerance")

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.move_id = None
        self._reset(None)

    def _reset(self, stage):
        self.stage = stage
        self.key = None
        self.index = 0
        self.goal = self.finish = self.status = None
        self.failed = False
        self.sent_checkpoints = set()
        self.requested_at = None
        self.still_since = self.still_pos = None
        self.ride_done = False
        self.mine_landed = False
        self.parking_target = None
        self.last_rejoin = None

    def stop(self, api):
        """Cancel only our own active command. Preserve the point across pauses."""
        movement, self.move_id = self.move_id, None
        if movement is not None and api.getbottargetposition() is not None:
            if self.key == "first_shop" and self.parking_target:
                self.parking_target = None
            return api.StopMoveToCoord(movement_id=movement)
        return True

    def on_position(self, api, position):
        """Cancel our command before a sync step can run from a stale bridge position."""
        movement = self.move_id
        if (movement is not None and self.mine_landed and position is not None
                and self._displaced(position, self.requested)):
            # The worker owns the cursor and rechecks the final position on its next tick.
            api.StopMoveToCoord(movement_id=movement)

    def fail(self, api, reason):
        self.failed = True
        self.stop(api)
        self.status = "Машина · " + reason
        return True

    def snapshot(self, position):
        if self.key == "mine_road" and self.requested_at is not None:
            # There is no active road target during the server transfer.
            return {"rejoin": self.status}
        if self.key:
            route = route_snapshot(self.key, POINTS[self.key], self.index, self.goal, position)
            if self.last_rejoin:
                route["rejoin"] = self.last_rejoin
            return route

    def _select(self, pos):
        if self.mine_landed:
            # After a confirmed skip, neither the bridge nor the tunnel is a
            # valid rejoin, even if the server briefly echoes an old position.
            key, landing = LANDINGS["mine_road"]
            path = POINTS[key]
            distance, offset = join_point(pos, path[landing:])
            if distance > JOIN_DISTANCE:
                self.status = "К шахте · позиция вне дороги после переноса, жду координаты у шахты"
                return False
            self.key, self.index, self.goal = key, landing + max(1, offset), path[-1]
            return True
        options = DRIVE_PATHS[self.stage]
        if self.stage == "drive_mine":
            # Stage 20 can start anywhere on the continuous approach from the
            # station. At the shared endpoint prefer the onward mine road.
            options += ("arzamas",)
        if options[0] in INITIAL:
            if math.dist(pos, POINTS[options[0]][0]) > 18:
                self.failed = True
                self.status = "Машина · начальная позиция вне записанного маршрута"
                return False
            self.key = options[0]
        else:
            allowed = []
            for key in options:
                distance, index = join_point(pos, POINTS[key])
                if distance <= JOIN_DISTANCE:
                    allowed.append((distance, key, index))
                elif key == "fuel" and join_point(pos, (GARAGE, POINTS[key][0]))[0] <= 3:
                    # Some garages place the car back at the entrance.
                    allowed.append((distance, key, 0))
            if not allowed:
                return False
            _, self.key, self.index = min(allowed, key=lambda match: match[0])
        self.goal = POINTS[self.key][-1]
        return True

    def _displaced(self, pos, target):
        """A position update can leave the old PyRakBR movement running."""
        key, index = self.key, self.index
        if key not in VIDEO_SECONDS:
            return False
        path = POINTS[key]
        if (key == "mine_road" and LANDINGS["mine_road"][1] < index < len(path) - 1
                and (self.move_id is not None or target is None)):
            # After a server correction even a sub-metre sample can be behind
            # the car. Reproject instead of retrying it or resuming after pause.
            here, ahead = path[index:index + 2]
            if segment_distance(pos, here, ahead) + 0.18 < math.dist(pos, here):
                return True
        if self.move_id is not None:
            # After a skip the callback may already have cancelled a stale command.
            # Rejoin the mine approach even for corrections within 36 metres.
            if target is None and not self.mine_landed:
                return not reachable(pos, self.requested)
            return segment_distance(pos, self.origin, self.requested) > RETRY_ROAD_DISTANCE
        if target is not None:
            return False
        # A pause can also hide a position change while we have no command.
        i = min(index, len(path) - 1)
        return segment_distance(pos, path[max(0, i - 1)], path[i]) > JOIN_DISTANCE

    def _move(self, api, pos, target, radius, label, tolerance, **motion):
        self.origin, self.requested, self.tolerance = pos, target, tolerance
        self.best, self.progress = math.dist(pos, target), self.clock()
        self.retries = 0
        self.motion = dict(mode="vehicle", completion_distance=radius, stop_on_dialog=True, **motion)
        return self._send_move(api, label)

    def _send_move(self, api, label):
        movement = api.MoveToCoord(*self.requested, **self.motion)
        if type(movement) is not int:
            return self.fail(api, "движок отклонил движение")
        self.move_id = movement
        self.status = label
        return True

    def _resume_leg(self, api, pos, distance, current):
        """Resume only the interrupted leg, keeping its speed and progress deadline."""
        if self.key not in VIDEO_SECONDS:
            return self.fail(api, "точка маршрута не достигнута")
        number = self.index + 1
        if segment_distance(pos, self.origin, self.requested) > RETRY_ROAD_DISTANCE:
            return self.fail(api, f"машина вне участка дороги к точке {number}")
        if self.retries >= MAX_RETRIES_WITHOUT_PROGRESS or self.clock() - self.progress > STALL_SECONDS:
            return self.fail(api, f"точка {number} не достигнута, осталось {distance:.2f} м")
        if not current() or api.getbotinterior() != 0 or api.getbottargetposition() is not None:
            return True
        self.retries += 1
        return self._send_move(api, f"{NAMES[self.key]} · продолжаю к точке {number} · осталось {distance:.2f} м")

    def _watch_active(self, api, pos, distance, current):
        stalled = self.clock() - self.progress
        if stalled > STALL_SECONDS:
            return self.fail(api, "нет движения к точке " + str(self.index + 1))
        if (self.key in VIDEO_SECONDS and distance > self.tolerance
                and self.retries < MAX_RETRIES_WITHOUT_PROGRESS
                and stalled >= (self.retries + 1) * RETRY_INTERVAL):
            # A command can remain active without producing a sync step. Share
            # the retry budget with interruptions and keep the original deadline.
            if self.stop(api) and point(api.getbotposition()) == pos:
                return self._resume_leg(api, pos, distance, current)
        return True

    def _checkpoint(self, api, pos, checkpoint):
        """QuestDrive fallback only before joining a later recorded road."""
        checkpoint = point(checkpoint)
        if (not checkpoint or math.dist(pos, checkpoint) > 40
                or abs(pos[2] - checkpoint[2]) > 4 or checkpoint in self.sent_checkpoints):
            self.status = ("Машина · после смены позиции жду координаты на дороге или контрольную точку"
                           if self.last_rejoin else "Машина · жду ближайший участок маршрута или контрольную точку")
            return True
        self.sent_checkpoints.add(checkpoint)
        if math.dist(pos, checkpoint) <= 1.5:
            self.status = "Машина · жду следующую контрольную точку"
            return True
        return self._move(api, pos, checkpoint, 1.5, "Машина · к контрольной точке", 3)

    def _wait_for_ride(self, api, pos, offer, current):
        """The recorded braking legs run to completion even if the banner is already visible."""
        now = self.clock()
        stop = POINTS[self.key][RIDE_STOPS[self.key]]
        if math.dist(pos, stop) > 0.3:
            # Projection just past the bridge stop must not strand the driver.
            self.still_since = None
            if self.key == "mine_road":
                self.ride_done = True
                return False
            self.index = RIDE_STOPS[self.key]
            return False
        if (api.getbottargetposition() is not None
                or point(api.session.players.bot.get_velocity()) != (0, 0, 0)):
            self.still_since = None
            self.status = "Машина · жду полной остановки перед пропуском поездки"
            return True
        if self.still_since is None or math.dist(pos, self.still_pos) > 0.01:
            self.still_since, self.still_pos = now, pos
        elapsed = now - self.still_since
        if not offer or now >= offer[0]:
            if self.key == "mine_road" and elapsed >= BRIDGE_WAIT:
                self.ride_done = True
                self.still_since = None
                return False
            self.status = "Машина · жду предложение пропустить поездку"
            return True
        self.status = "Машина · проверяю полную остановку перед ответом «Да»"
        if elapsed < STOP_SECONDS or not current() or not api.is_connected() or api.getbotinterior() != 0:
            return True
        if (self.clock() >= offer[0] or api.getbottargetposition() is not None
                or point(api.getbotposition()) != pos
                or point(api.session.players.bot.get_velocity()) != (0, 0, 0)):
            self.still_since = None
            return True
        _, notification, button = offer
        self.requested_at = now
        self.still_since = None
        # Both captured answers use t=0 and omit c, unlike the generic
        # send_notification_response helper which would echo t=5 and add c.
        sent = api.session.send_json(13, {"b": button, "s": notification, "t": 0},
                                     packet_name="interface_notification_response")
        if sent is False:
            return self.fail(api, "ответ на предложение поездки отклонён")
        self.status = "Машина · нажал «Да» после остановки, жду перенос"
        return True

    def _arrive(self, api, pos, parking):
        if self.key == "first_shop":
            # The live pin can replace the parking bay only after point 26.
            if (point(parking) and parking != self.parking_target and math.dist(pos, parking) <= 15
                    and math.dist(pos, POINTS[self.key][-1]) <= 15 and math.dist(pos, parking) > 0.8):
                self.goal = self.parking_target = parking
                self.finish = None
                return self._move(api, pos, parking, 0.5, "24/7 · подъезд к метке парковки", 0.8)
        self.finish = "exit" if self.key in ("first_shop", "pull_out", "home_park") else "wait"
        self.status = NAMES[self.key] + " · " + {
            "styling": "жду перехода в гараж", "fuel": "жду меню заправки",
            "arzamas": "жду задания ехать к шахте", "mine_road": "жду задания войти в шахту",
        }.get(self.key, "остановка на парковке")
        return True

    def tick(self, api, stage, ready, driver, *, answered=False, parking=None, icons=None,
             checkpoint=None, offer=None, current=lambda: True, awaiting_hud=False, departing=False):
        """Own vehicle movement exclusively, including waits for calls and transfers."""
        early = stage == "enter_second_car" and departing
        if early:
            stage = "drive_arzamas"
        if (stage == "drive_mine" and self.stage == "drive_arzamas" and self.key == "arzamas"
                and self.move_id is not None and api.getbottargetposition() is not None):
            # Keep an in-flight turn. If the task change cancelled movement,
            # let the normal stage reset rejoin from the current position.
            self.stage = stage
        if (stage == "enter_mine" and driver and self.key == "mine_road"
                and self.index >= MINE_BRAKE_INDEX and not self.finish and not self.failed):
            # The entrance task can appear as we cross the pin, before braking ends.
            stage = "drive_mine"
        if (self.stage == "drive_mine" and stage in (None, "drive_arzamas")
                and (self.requested_at is not None or self.mine_landed)):
            # A hidden or stale HUD must not undo an accepted shortcut.
            self.stop(api)
            self.still_since = None
            self.status = "К шахте · жду возвращения задания после переноса"
            return True
        if stage != self.stage:
            self.stop(api)
            self._reset(stage)
        if stage not in DRIVE_PATHS:
            return False
        if self.failed:
            return True
        if self.requested_at is not None:
            # The 15 seconds cover the server's reply. A timely arrival still
            # needs its full stop, but a new correction cannot renew the deadline.
            deadline = self.requested_at + 15
            settling = (self.key == "mine_road" and self.still_since is not None
                        and self.still_since < deadline)
            if self.clock() >= deadline and not settling:
                return self.fail(api, "за 15 с сервер не подтвердил перенос после пропуска поездки")
        pos = point(api.getbotposition())
        if not ready or not driver or api.getbotinterior() != 0 or not pos:
            self.still_since = None
            self.stop(api)
            if self.requested_at is not None:
                self.status = "Машина · жду переноса и подтверждения водительского места"
                return True
            self.status = "Машина · жду управления и подтверждения позиции водителя"
            return False
        if not current():
            self.still_since = None
            self.stop(api)
            return True
        # RakSAMP lets an already confirmed drive finish the current leg while
        # waiting for the HUD to return after closing Slava's first subtitle.
        if self.key == "first_shop" and awaiting_hud and answered:
            self.status = "24/7 · жду возвращения задания после звонка Славы"
            return True
        target = api.getbottargetposition()
        if self.requested_at is not None:
            # Never drive across the gap, even if a checkpoint or a position
            # correction arrives while the server is processing the response.
            key, landing = LANDINGS[self.key]
            arrival = POINTS[key][landing]
            mine = key == "mine_road"
            if target is not None or math.dist(pos, arrival) > (2 if mine else JOIN_DISTANCE):
                self.still_since = None
                self.status = "Машина · жду подтверждения переноса от сервера"
                return True
            if mine:
                # The server restores the seat and corrects Z after the first position.
                self.status = "К шахте · жду полной остановки машины после переноса"
                if point(api.session.players.bot.get_velocity()) != (0, 0, 0):
                    self.still_since = None
                    return True
                now = self.clock()
                if self.still_since is None or math.dist(pos, self.still_pos) > 0.1:
                    self.still_since, self.still_pos = now, pos
                if now - self.still_since < LANDING_SECONDS:
                    return True
                self.mine_landed = True
                self.key = self.goal = None  # Select the next point from the actual position.
            else:
                self.key, self.index, self.goal = key, landing, POINTS[key][-1]
            self.requested_at = self.still_since = None
            self.ride_done = True
            self.last_rejoin = "Сервер подтвердил перенос · " + NAMES[key]
        if target is not None:
            self.still_since = None
        if self.move_id is not None:
            if target is None:
                # The sync thread can finish between the position and target reads.
                # Check the final position before retrying or advancing the cursor.
                pos = point(api.getbotposition())
                if pos is None:
                    self.status = "Машина · жду подтверждения позиции после движения"
                    return True
            elif not point(target) or math.dist(target, self.requested) > 0.1:
                self.move_id = None
                self.status = "Машина · жду завершения другого движения"
                return True
        if self._displaced(pos, target):
            # Do this before the stall timer. Driving to the old target from
            # a corrected position would cut across the bends and road heights.
            previous = f"{NAMES[self.key]} · точка {min(self.index + 1, len(POINTS[self.key]))}"
            stopped = self.stop(api)
            self.still_since = None
            self.key = self.goal = self.finish = None
            self.index = 0
            self.status = "Машина · позиция изменилась, проверяю маршрут"
            if stopped is False or not current() or api.getbotinterior() != 0:
                return True
            target = api.getbottargetposition()
            pos = point(api.getbotposition())
            if target is not None or not pos:
                return True
            self.last_rejoin = f"Смена позиции · прежняя цель «{previous}» · XYZ {pos[0]:.2f}, {pos[1]:.2f}, {pos[2]:.2f}"
        if self.move_id is not None:
            distance = math.dist(pos, self.requested)
            if distance < self.best - 0.1:
                self.best, self.progress, self.retries = distance, self.clock(), 0
            if target is not None:
                return self._watch_active(api, pos, distance, current)
            self.move_id = None
            if distance > self.tolerance:
                return self._resume_leg(api, pos, distance, current)
            if self.key and self.index < len(POINTS[self.key]):
                self.index += 1
        if target is not None:
            self.status = "Машина · жду завершения другого движения"
            return True
        if early and self.key is None and math.dist(pos, POINTS["arzamas"][0]) > 4:
            self.status = "24/7 · жду машину на парковке АЗС"
            return True
        if self.key is None and not self._select(pos):
            return self.failed or self.mine_landed or self._checkpoint(api, pos, checkpoint)

        path = POINTS[self.key]
        if (self.key == "styling" and self.index < len(path) and point(parking)
                and math.dist(parking, GARAGE) <= 12):
            self.goal = parking
        while True:
            if (self.key in RIDE_STOPS and self.index == RIDE_STOPS[self.key] + 1
                    and not self.ride_done and self._wait_for_ride(api, pos, offer, current)):
                return True
            if self.index >= len(path):
                if self.key != "arzamas" or stage != "drive_mine":
                    return self._arrive(api, pos, parking)
                # The last Arzamas point is also the first mine point.
                self.key, self.index = "mine_road", 1
                path = POINTS[self.key]
                self.goal = path[-1]
            if early and self.index >= DEPARTURE_LIMIT:
                self.status = "Выезд с АЗС · жду задание ехать в Арзамас"
                return True
            if self.key == "first_shop" and self.index > CALL_GATE_INDEX and not answered:
                self.status = "24/7 · жду звонка Дяди Славы по пути к магазину"
                return True
            if self.key == "arzamas" and self.index > MINE_CALL_INDEX and stage != "drive_mine" and not answered:
                self.status = "Развязка Арзамаса · жду звонка Дяди Славы о шахте"
                return True
            last = self.index == len(path) - 1
            if last and self.key in PRECISE:
                self.goal = nearby_goal(icons or {}, self.key) or path[-1]
            target = self.goal if last else path[self.index]
            timed = self.key in VIDEO_SECONDS and self.index > 0
            if timed:
                tolerance, radius, completion = 0.18, 0.1, 0.18
            elif self.key in INITIAL:
                garage = last and self.key == "styling"
                tolerance, radius, completion = (0.8, 0.5, 3) if garage else (2, 1.5, 3)
            else:
                precise = last and self.key in PRECISE
                tolerance, radius = (0.45, 0.25) if precise else (1.8, 1.2)
                completion = tolerance
            if math.dist(pos, target) > tolerance:
                break
            self.index += 1

        if self.key in INITIAL:
            # Even after a pause or position correction, only resume on this leg.
            origin = path[max(0, self.index - 1)]
            if join_point(pos, (origin, target))[0] > 18:
                return self.fail(api, "машина покинула текущий участок дороги")
        elif not reachable(pos, target):
            self.status = "Машина · жду возвращения на записанную дорогу"
            return True
        label = f"{NAMES[self.key]} · за рулём · точка {self.index + 1}/{len(path)}"
        if timed:
            times = VIDEO_SECONDS[self.key]
            keys = DRIVE_KEYS[self.key][self.index]
            motion = recorded_motion(math.dist(pos, target), times, self.index, keys, 10.0)
            if ((self.key == "arzamas" and times[self.index] <= 366.15)
                    or (self.key == "home_road" and times[self.index] <= 258.5)):
                # The car is still rolling backwards when the throttle comes on.
                motion["movement_direction_control"] = (False, True, 0)
                label = ("Выезд с АЗС" if self.key == "arzamas" else "Выезд от шахты") + " · задний ход"
            return self._move(api, pos, target, radius, label, completion, randomization=0, **motion)
        return self._move(api, pos, target, radius, label, completion)
