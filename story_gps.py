"""Stage-scoped telemetry, fresh road checkpoints and destination icons."""
import math

DRIVE_PATHS = {
    "drive_shop": ("first_shop",),
    "drive_style": ("styling",),
    "drive_fuel": ("fuel",),
    "leave_fuel": ("pull_out",),
    "drive_arzamas": ("arzamas",),
    "drive_mine": ("mine_road",),
    "return_final": ("home_road", "home_park"),
}
DRIVE_TASKS = frozenset(DRIVE_PATHS)
ARRIVAL = 1.0
# Destination pins are removed on map-icon events, but a hostile or noisy
# server can still stream more than expected; keep the resident set bounded.
ICONS_CAP = 64


def point(value):
    if (isinstance(value, (tuple, list)) and len(value) == 3
            and all(type(v) in (int, float) and math.isfinite(v) for v in value)):
        return tuple(value)
    return None


def route_snapshot(key, path, index, goal, position):
    """Include bends, and use the accepted live endpoint for the last segment."""
    total = len(path)
    current = min(index, total - 1)
    target = goal if current == total - 1 else path[current]
    pos = point(position)
    left = None
    if pos:
        tail = [pos, *path[current:-1], goal]
        left = round(sum(math.dist(a, b) for a, b in zip(tail, tail[1:])), 1)
    return {"leg": key, "index": current + 1, "total": total,
            "target": target, "goal": goal, "remaining": left}


class GPSFeed:
    """Called under the worker's existing lock. Stage-scoped live snapshots."""
    __slots__ = ("checkpoint", "icons", "race", "race_radius", "stage")

    def __init__(self):
        self.stage = None
        self.checkpoint = None
        self.race = None
        self.race_radius = ARRIVAL
        self.icons = {}

    def enter(self, stage):
        if stage != self.stage:
            self.stage = stage
            self.checkpoint = self.race = None
            self.race_radius = ARRIVAL
            self.icons.clear()

    def set_checkpoint(self, value):
        if self.stage in DRIVE_TASKS:
            self.checkpoint = point(value[:3]) if isinstance(value, (tuple, list)) else None

    def set_race(self, value):
        if self.stage in DRIVE_TASKS:
            value = value if isinstance(value, dict) else {}
            self.race = (point(value.get("position")), point(value.get("next"))) if value else None
            if self.race and self.race[0] is None:
                self.race = None
            radius = value.get("radius") if value else None
            self.race_radius = min(5.0, max(ARRIVAL, radius)) if type(radius) in (int,float) and math.isfinite(radius) else ARRIVAL

    def set_icon(self, icon_id, value):
        self.icons.pop(icon_id, None)
        if (self.stage in DRIVE_TASKS and isinstance(value, dict)
                and value.get("type") == 85 and value.get("style") == 0):
            p = point(value.get("position"))
            if p is not None:
                if len(self.icons) >= ICONS_CAP and icon_id not in self.icons:
                    self.icons.pop(next(iter(self.icons)))  # drop the oldest pin
                self.icons[icon_id] = p

    def snapshot(self):
        # A map icon alone is only a candidate, not confirmed road geometry.
        icons = tuple(set(self.icons.values()))
        goal = self.checkpoint
        if goal is None and len(icons) == 1:
            goal = icons[0]
        return {"stage":self.stage, "goal":goal, "race":self.race, "race_radius":self.race_radius,
                "ambiguous": self.checkpoint is None and len(icons)>1}

    def road_checkpoint(self):
        """RakSAMP QuestDrive accepts a single current checkpoint, never an icon or a future point."""
        targets = {p for p in (self.checkpoint, self.race[0] if self.race else None) if p}
        return targets.pop() if len(targets) == 1 else None
