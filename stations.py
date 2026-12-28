"""Spawn stations (вокзалы) of the game map.

The bot reports the player's spawn as the nearest station name instead of raw
coordinates; anything farther than 500 m from every station is «вне вокзалов».
Distances are horizontal (X/Y) world meters.
"""
import math

SPAWN_RADIUS = 500.0

STATIONS = {
    "Лыткарино": (-2422.01, 200.9, 26.13),
    "Нижегородск": (-2669.75, 2007.16, 11.24),
    "Южный Нижегородск": (-2155.85, 1559.76, 9.88),
    "Батырево": (1807.63, 2517.39, 13.79),
    "Южный": (2741.89, -2448.91, 21.81),
    "Арзамас": (843.65, 794.79, 12.47),
}

STATION_NAMES = list(STATIONS)


def distance(a, b):
    """Horizontal world meters between two (x, y, z) points."""
    return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1]))


def nearest_station(position):
    """((name, distance), ...) → closest (name, distance_m) or None.

    `position` is [x, y, z]; anything malformed gives None.
    """
    if not isinstance(position, (list, tuple)) or len(position) != 3:
        return None
    try:
        point = (float(position[0]), float(position[1]), float(position[2]))
    except (TypeError, ValueError):
        return None
    best = None
    for name, coords in STATIONS.items():
        meters = distance(point, coords)
        if best is None or meters < best[1]:
            best = (name, meters)
    return best


def station_at(position, radius=SPAWN_RADIUS):
    """Station name if the position is within `radius` meters of one, else None."""
    best = nearest_station(position)
    if best is None or best[1] > radius:
        return None
    return best[0]


def match_station(text):
    """Canonical station name for user input (exact, case-insensitive or a
    unique substring), or None."""
    value = " ".join(str(text or "").split()).casefold()
    if not value:
        return None
    for name in STATIONS:
        if name.casefold() == value:
            return name
    hits = [name for name in STATIONS if value in name.casefold()]
    return hits[0] if len(hits) == 1 else None
