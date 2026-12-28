"""Shared immutable BRTR recordings and per-client playback."""
import math
import struct
from bisect import bisect_right
from functools import lru_cache
from pathlib import Path

ROUTES = {
    7: ("car", "Магазин 24/7"),
    12: ("styling", "Стайлинг-центр"),
    13: ("fuel", "Заправка"),
    15: ("fuel_exit", "Выезд с АЗС"),
    20: ("arzamas", "Арзамас"),
    22: ("mine_approach", "Подъезд к шахте"),
    28: ("return", "Обратная дорога"),
    29: ("uncle_approach", "Возвращение к Славе"),
}


@lru_cache(maxsize=8)
def load_car_route(key):
    path = Path(__file__).with_name("routes") / f"tutorial_{ROUTES[key][0]}_route.bin"
    raw = path.read_bytes()
    if raw[:4] != b"BRTR" or len(raw) < 6:
        raise ValueError(f"Bad route header: {path.name}")
    count = struct.unpack_from("<H", raw, 4)[0]
    if len(raw) != 6 + count * 70 or count < 2:
        raise ValueError(f"Bad route length: {path.name}")
    times, frames = [], []
    for offset in range(6, len(raw), 70):
        timestamp, packet = struct.unpack_from("<f66s", raw, offset)
        if (packet[0] != 0x22 or not math.isfinite(timestamp)
                or times and timestamp < times[-1]
                or not all(map(math.isfinite, struct.unpack_from("<10f", packet, 9)))):
            raise ValueError(f"Invalid frame in {path.name}")
        times.append(timestamp)
        frames.append(packet)
    return tuple(times), tuple(frames)


def progress_text(progress):
    if not isinstance(progress, dict):
        return ""
    name, point, total = (progress.get(k) for k in ("name", "point", "total"))
    if not name or type(point) is not int or type(total) is not int or not 1 <= point <= total:
        return ""
    return f"{name} · {point}/{total}"


class Drive:
    def __init__(self, key):
        self.key = key
        self.times, self.frames = load_car_route(key)
        self.index = -1
        self.started = None
        self.vehicle = None

    @property
    def done(self):
        return self.index == len(self.frames) - 1

    def progress(self):
        return dict(name=ROUTES[self.key][1], point=max(1, self.index + 1), total=len(self.frames))

    def advance(self, player, now, call_finished, confirmed_transfer=False):
        vehicle = player.get_current_vehicle_id()
        if not vehicle:
            return False
        if self.started is None:
            start = struct.unpack_from("<3f", self.frames[0], 25)
            if math.dist(player.get_position(), start) > 5 and not confirmed_transfer:
                return False
            self.started, self.vehicle = now, vehicle
        if self.vehicle != vehicle:
            return False
        target = max(0, bisect_right(self.times, (now - self.started) * 1.25) - 1)
        if self.key == 7 and not call_finished:
            target = min(target, len(self.frames) - 50)
        self.index = min(target, self.index + 2, len(self.frames) - 1)
        # Apply only recorded motion. The engine supplies live vehicle ID, health and equipment.
        frame = self.frames[self.index]
        player.lr, player.ud, player.keys = struct.unpack_from("<3H", frame, 3)
        player.update_quaternion(*struct.unpack_from("<4f", frame, 9))
        player.update_vehicle_position(*struct.unpack_from("<3f", frame, 25))
        velocity = struct.unpack_from("<3f", frame, 37)
        player.update_vehicle_velocity(*(v * 1.25 for v in velocity))
        return True
