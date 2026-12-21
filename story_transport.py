"""Parking and the assigned tutorial car. Never choose the nearest arbitrary vehicle."""
import math
import time

from story_gps import point
from story_kiosk import START
from story_drive import POINTS
from story_shop import parking_marker

ENTER_CAR = {"enter_first", "enter_style_car", "enter_second_car", "enter_return_car"}
BOARDING = ENTER_CAR | {"drive_style"}
PARKING_STOPS = {"drive_shop": "first_shop", "medkit_buy": "first_shop",
                 "leave_fuel": "pull_out", "canister": "pull_out",
                 "enter_mine": "mine_park", "return_final": "home_park"}
# Standing position at the parking prompt in the first recording.
PARKING = (2747.40, -2424.43, 21.83)


def position_of(vehicle):
    if not isinstance(vehicle, dict) or vehicle.get("interior", 0) != 0:
        return None
    return point([vehicle.get(axis) for axis in ("x", "y", "z")])


def nearby_pins(pos, checkpoint, icons):
    pin = point(checkpoint[:3]) if isinstance(checkpoint, (list, tuple)) else None
    pins = {point(m.get("position")) for m in icons.values()
            if isinstance(m, dict) and m.get("type") == 85 and m.get("style") == 0}
    return {p for p in pins | {pin} if p and math.dist(pos, p) <= 40 and abs(pos[2] - p[2]) <= 4}


def nearby_cars(vehicles, here):
    """RakSAMP tutorial stream, limited to 40 m and the same level."""
    if not isinstance(vehicles, dict) or not here:
        return {}
    result = {}
    for key, row in vehicles.items():
        pos = position_of(row)
        if (type(key) is int and 0 < key < 65535 and pos and row.get("vehicle_id", key) == key
                and math.dist(here, pos) <= 40 and abs(here[2] - pos[2]) <= 4):
            result[key] = (row.get("model_id"), pos)
    return result


class StoryTransport:
    def __init__(self):
        self.before_call = None
        self.car = self.parked = self.parked_at = None
        self.return_move = None
        self.approach_phase = None
        self.boarding = None
        self.engine_sent = False
        self.engine_status = self.engine_error = None
        self.stopped = self.left_at = None
        self.exit_requested = None

    def first_engine(self, api, stage):
        """As in RakSAMP, /e is a toggle reserved for the explicit start task."""
        if stage not in ("enter_first", "start_engine", "drive_shop"):
            return None
        if self.engine_error:
            return self.engine_error
        if api.getbotsyncstate() == "onfoot" and stage != "start_engine":
            return None
        if not self.driving_assigned(api):
            return "Двигатель · жду посадки на место водителя сюжетной машины"
        if stage == "drive_shop":
            self.parked = self.car
            return None
        if stage != "start_engine":
            return "Машина · за рулём, жду новое задание"
        if self.engine_sent:
            return "Двигатель · /e отправлена, жду задание ехать в 24/7"
        if not api.session.connected:
            return "Двигатель · нет соединения с игрой"
        self.engine_sent = True
        try:
            if api.sendchat("/e") is False:
                raise ValueError("rejected")
        except Exception as exc:
            self.engine_error = "Двигатель · ошибка отправки /e · " + type(exc).__name__
            return self.engine_error
        self.engine_status = f"Машина ID {self.car[0]} · за рулём, команда /e отправлена"
        return self.engine_status

    def parking(self, actions, api, stand, checkpoint, icons, interact):
        if "dialog" in actions.sent or "parking_button" in actions.sent:
            return
        pos = point(api.getbotposition())
        if not pos or api.getbotinterior() != 0 or api.getbottargetposition() is not None:
            return
        pins = nearby_pins(pos, checkpoint, icons)
        if point(stand):
            pins = {p for p in pins if math.dist(p[:2], stand[:2]) > 3}
        recorded = point(stand) and math.dist(stand, START) <= 3
        at_bay = not pins and math.dist(pos, PARKING) <= 0.45
        if at_bay or (recorded and math.dist(pos, PARKING) <= 25):
            target = PARKING
        elif len(pins) == 1:
            target = pins.pop()
        else:
            actions.status = "Парковка · жду метку задания"
            return
        if math.dist(pos, target) > 1.1:
            return actions._once("parking_walk", lambda: api.MoveToCoord(
                *target, mode="walk", completion_distance=0.3, randomization=0, stop_on_dialog=True),
                "Подход к парковке")
        return actions._once("parking_button", interact, "Парковка · вызов транспорта")

    def remember(self, api):
        if self.before_call is None:
            self.before_call = set(api.getallvehicles())

    def driving_assigned(self, api):
        if not self.car or api.getbotsyncstate() not in ("vehicle", "driver", "invehicle"):
            return False
        seat = api.getbotvehicle()
        return (isinstance(seat, dict) and type(seat.get("vehicle_id")) is int
                and seat["vehicle_id"] == self.car[0] and type(seat.get("seat_id")) is int
                and seat["seat_id"] == 0)

    def stop_return(self, api):
        movement, self.return_move = self.return_move, None
        if movement is not None:
            self.approach_phase = None
            if api.getbottargetposition() is not None:
                api.StopMoveToCoord(movement_id=movement)

    def _candidate(self, api, actions, stage, here, checkpoint, icons):
        vehicles = api.getallvehicles()
        nearby = nearby_cars(vehicles, here)
        pins = nearby_pins(here, checkpoint, icons)
        if stage == "enter_first":
            if len(nearby) != 1 or self.car:
                return None
            key, (model, pos) = next(iter(nearby.items()))
            if self.before_call is not None and key in self.before_call:
                return None
            # Keep RakBot's evidence of assignment when the scene isn't isolated.
            marked = len(pins) == 1 and math.dist(pos, next(iter(pins))) <= 2.5
            new_at_bay = (not pins and actions.parking_called and self.before_call is not None
                          and math.dist(pos, POINTS["first_shop"][0]) <= 1.5)
            if marked or new_at_bay:
                return key, model, pos
            return None
        if not self.car or self.car != self.parked or not nearby:
            return None
        key, model = self.car
        if key in nearby:
            seen_model, pos = nearby[key]
            if model != seen_model:
                return None
            # With other cars in range RakSAMP also requires the rental GPS pin.
            if len(nearby) == 1 or (len(pins) == 1 and math.dist(pos, next(iter(pins))) <= 8):
                return key, model, pos
        elif (key not in vehicles and len(nearby) == 1 and self.parked_at and model is not None):
            new_key, (seen_model, pos) = next(iter(nearby.items()))
            if model == seen_model and math.dist(pos, self.parked_at) <= 3:
                return new_key, model, pos
        return None

    def enter(self, actions, api, stage, checkpoint, icons, *, current=lambda: True):
        """Approach the live car once, board within 5 m, then await driver sync."""
        if stage != actions.stage or stage not in BOARDING or not current():
            return
        phase = "enter_style_car" if stage == "drive_style" else stage
        if self.boarding == phase or api.getbottargetposition() is not None:
            return
        self.return_move = None
        here = point(api.getbotposition())
        seat = api.getbotvehicle()
        if (not here or api.getbotinterior() != 0 or api.getbotsyncstate() != "onfoot"
                or isinstance(seat, dict) and seat.get("vehicle_id")):
            return
        match = self._candidate(api, actions, stage, here, checkpoint, icons)
        if not match:
            actions.status = "Посадка · жду однозначную метку сюжетной машины"
            return
        key, model, location = match
        if math.dist(here, location) > 5:
            if self.approach_phase == phase:
                actions.status = "Посадка · машина осталась за пределами 5 м"
                return
            if not current():
                return
            self.approach_phase = phase
            move = api.MoveToCoord(*location, mode="walk", stop_on_dialog=True)
            if type(move) is not int:
                actions.status = "Посадка · движок отклонил подход к машине"
            else:
                self.return_move = move
                actions.status = f"Подход к машине ID {key}"
            return actions.status

        def board():
            live = api.getvehicle(key)
            pos, target = point(api.getbotposition()), position_of(live)
            if (not pos or not target or live.get("model_id") != model or live.get("vehicle_id", key) != key
                    or math.dist(pos, target) > 5 or math.dist(target, location) > 1.5
                    or api.getbotinterior() != 0 or api.getbotsyncstate() != "onfoot" or not current()):
                return False
            self.boarding = phase  # The destination may precede the new driver state.
            if not api.setbotvehicle(key, seat_id=0):
                return False
            self.car = (key, model)
            self.exit_requested = self.stopped = None
            return True
        return actions._once("drive", board, f"Посадка за руль машины ID {key}")

    def exit(self, actions, api, *, parking=None):
        """Leave once after a stable stop at the current stage's parking place."""
        key = PARKING_STOPS.get(actions.stage)
        if not key or self.exit_requested == key:
            return
        here = point(api.getbotposition())
        if (not self.driving_assigned(api) or api.getbotinterior() != 0
                or api.getbottargetposition() is not None or not here):
            self.stopped = None
            return
        shop = key == "first_shop"
        if shop and parking_marker(parking):
            near = math.dist(here, parking) <= 0.8
        else:
            near = math.dist(here, POINTS[key][-1]) <= (15 if shop else 4)
        if not near:
            self.stopped = None
            actions.status = "Машина · жду остановки на сюжетной парковке"
            return
        now = time.monotonic()
        if not self.stopped or self.stopped[0] != key or math.dist(here, self.stopped[1]) > 0.5:
            self.stopped = key, here, now
        # The station call controller already checks for a one-second stop.
        delay = 2 if shop else 0 if key == "pull_out" else 1
        if now - self.stopped[2] < delay:
            actions.status = "Машина · остановился перед выходом"
            return

        def leave():
            self.exit_requested = key
            self.parked, self.parked_at = self.car, here
            if not api.setbotvehicle(0):
                return False
            if shop:
                self.left_at = time.monotonic()
            return True
        return actions._once("leave_car", leave, "Выход из сюжетной машины")
