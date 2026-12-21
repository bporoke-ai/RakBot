"""Alternative Slava tracks from blackhubadmin-pixel/raksamp at c2a060d.

The JSON contains FIRST_SHOP_ROUTE, FIRST_SHOP_FOOT_ROUTE, the styling
ROUTE and the twenty tracks from story_paths.json. Only two pairs are
separated by a server-controlled ride. Never interpolate across those gaps.
"""
import json
import math
from functools import lru_cache
from pathlib import Path

from slava_routes import segment_distance
from story_gps import point
from tutorial import normalize


REFERENCE = {
    "drive_shop.vehicle": "first_shop", "drive_shop.walk": "first_door",
    "drive_style.vehicle": "styling", "drive_fuel.vehicle": "fuel",
    "leave_fuel.vehicle": "pull_out", "canister.walk": "canister",
    "enter_shop.walk": "second_door", "repair_buy.walk": "repair",
    "exit_second_shop.walk": "second_exit", "enter_second_car.walk": "second_return",
    "drive_arzamas.vehicle": "arzamas", "drive_mine.vehicle": "mine_road",
    "enter_mine.walk": "mine_door", "uniform.walk": "locker", "dig.walk": "ore",
    "deliver_ore.walk": "belt", "quit_mine.walk": "foreman", "exit_mine.walk": "mine_exit",
    "enter_return_car.walk": "mine_return", "return_final.vehicle": "home_road",
    "return_final.walk": "farewell",
}
AFTER_RIDE = {"drive_mine.vehicle": "mine_park", "return_final.vehicle": "home_park"}
STYLING_ENTRANCE = (2314.316650390625, -2607.40625, 20.975709915161133)


@lru_cache(maxsize=1)
def tracks():
    return json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))


@lru_cache(maxsize=None)
def steps(name):
    """Preserve each bend while keeping movement requests short."""
    track = tracks()[name]
    points = track["points"]
    limit = 10 if track["mode"] == "vehicle" else 4
    path = [points[0]]
    for a, b in zip(points, points[1:]):
        count = math.ceil(math.dist(a, b) / limit)
        for i in range(1, count):
            path.append(tuple(x + (y - x) * i / count for x, y in zip(a, b)))
        path.append(b)
    return path


def distance(pos, path):
    return min(segment_distance(pos, a, b) for a, b in zip(path, path[1:]))


def alternative(key, pos, original):
    """Choose once at entry, preferring the denser original in shared sections."""
    name = REFERENCE.get(key)
    if not name:
        return None
    vehicle = key.endswith(".vehicle")
    path = steps(name)
    if name == "fuel" and segment_distance(pos, STYLING_ENTRANCE, path[0]) <= 3:
        # A different garage exit can leave the car at the entrance.
        if math.dist(pos, path[0]) > 8:
            midway = tuple((x + y) / 2 for x, y in zip(STYLING_ENTRANCE, path[0]))
            return name, [STYLING_ENTRANCE, midway, *path]

    gap = distance(pos, original)
    margin = 1.5 if vehicle else 0.75
    if gap <= margin or distance(pos, path) > min(8 if vehicle else 2.5, gap - margin):
        return None
    if key in AFTER_RIDE:
        # Without a live offer, continue along the complete RakBot road.
        # Join the same carriageway immediately before the missing stretch.
        i = min(range(len(original)), key=lambda j: math.dist(original[j], path[-1]))
        if math.dist(original[i], path[-1]) > 6:
            return None
        path = path + original[i + 1:]
    return name, path


def marker_goal(key, icons):
    """Only refine the final step with an unambiguous live quest marker."""
    name = AFTER_RIDE.get(key, REFERENCE.get(key))
    if name not in ("styling", "fuel", "pull_out", "mine_park", "mine_door",
                    "ore", "belt", "foreman", "home_park", "farewell") or not isinstance(icons, dict):
        return None
    anchor = STYLING_ENTRANCE if name == "styling" else tracks()[name]["points"][-1]
    matches = []
    for row in icons.values():
        if not isinstance(row, dict) or row.get("type") != 85 or row.get("style") != 0:
            continue
        xyz = point(row.get("position"))
        if xyz and math.dist(xyz, anchor) <= (12 if name == "styling" else 2):
            if key.endswith(".vehicle"):
                xyz = (*xyz[:2], anchor[2])
            matches.append(xyz)
    return matches[0] if len(matches) == 1 else None


def ride_offer(data, now):
    """Recognize only the recorded free ride prompt, including its live IDs."""
    if (isinstance(data, dict) and set(data) == {"o", "t", "i", "d", "s", "k", "b"}
            and normalize(data["i"]) == "хочешь пропустить поездку?"
            and normalize(data["k"]) == "да"
            and all(type(data[k]) is int for k in ("o", "t", "s", "b", "d"))
            and data["o"] == 1 and 1 <= data["d"] <= 60 and 0 <= data["t"] <= 255
            and 0 <= data["s"] <= 2147483647 and 0 <= data["b"] <= 255):
        return now + min(10, data["d"]), data["t"], data["s"], data["b"]


def at_ride_offer(key, pos):
    path = tracks()[REFERENCE[key]]["points"]
    return math.dist(pos, path[-1]) <= 75 and distance(pos, path) <= 8
