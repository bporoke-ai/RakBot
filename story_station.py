"""The station stop and Slava's instructions before the second 24/7 visit."""
import math
import re

from story_gps import point
from story_guard import task_key
from story_shop import pickup_near

# Centre of the streamed pickup. The menu opens while still walking towards it.
PUMP = (2241.567627, -1783.595337, 21.756336)
# A server dialog stops the walk immediately (observed at 1.73 m). This
# applies only to that window. Requesting the pickup still requires 0.5 m.
PUMP_DIALOG_RADIUS = 2.0
PUMP_SETTLE = 0.25
STATION = (2240.49, -1783.95, 20.94)
PARKED = (2199.32, -1786.51, 20.98)


def near(xyz, anchor, radius):
    return point(xyz) is not None and math.dist(xyz, anchor) <= radius


def canister_pickup(api):
    # One ID is reused for the information icon, canister and shop entrance.
    return pickup_near(api, PUMP, 1650, 2)


def canister_contact(api):
    match = canister_pickup(api)
    if (match and api.getbotinterior() == 0 and api.getbotsyncstate() == "onfoot"
            and near(api.getbotposition(), match[1], PUMP_DIALOG_RADIUS)):
        return match


def tutorial_offer(data, now):
    """Recognize only the observed in-game 95 octane offer on interface 2."""
    if (data.get("o") != 1 or data.get("c") or data.get("currency", "RUB_GAME") != "RUB_GAME"
            or any(data.get(k) for k in ("premium", "paid", "donate", "disabled"))
            or not data.get("available", True) or not data.get("enabled", True)):
        return None
    title = re.sub(r"\[/?color(?:=#[a-f0-9]{6})?\]", "", task_key(data.get("h")))
    grade, limit, prices = data.get("r"), data.get("m"), data.get("ma")
    if (title != "рекомендуемый тип топлива: 95" or type(grade) is not int or grade != 1
            or type(data.get("v")) is not int or data["v"] != 1
            or type(limit) is not int or not 1 < limit <= 500
            or not isinstance(prices, list) or len(prices) != 5
            or type(prices[grade]) is not int or not 0 <= prices[grade] <= 25):
        return None
    liters = min(5, limit - 1)
    return now, liters, prices[grade] * liters


class StationStop:
    """Keep the last successful phone line and the new task across callback order."""
    __slots__ = ("call_done", "deadline", "first_line", "offer", "parked", "task_seen")

    def __init__(self):
        self.offer = None
        self.deadline = None
        self.first_line = False
        self.parked = None
        self.call_done = False
        self.task_seen = False

    def answered(self, now):
        self.deadline = now + 30
        self.first_line = False
        self.parked = None
        self.call_done = self.task_seen = False

    def parking_wait(self, api, now):
        if not self.first_line:
            return "АЗС · на парковке, жду звонка Славы"
        pos = point(api.getbotposition())
        if (not near(pos, PARKED, 4) or api.getbotinterior() != 0
                or api.getbottargetposition() is not None):
            self.parked = None
            return "АЗС · жду остановки машины на парковке"
        if not self.parked or not near(pos, self.parked[1], .5):
            self.parked = (now, pos)
        if now - self.parked[0] < 1:
            return "АЗС · остановился, жду перед выходом из машины"

    def finished(self, now):
        self.call_done = self.deadline is not None and now < self.deadline

    def canister_task(self, now):
        self.task_seen = self.deadline is not None and now < self.deadline

    @property
    def can_buy(self):
        return self.call_done and self.task_seen

    def wait(self, stage, on_foot, now):
        if stage == "leave_fuel":
            if self.deadline is not None and now >= self.deadline:
                return "АЗС · истекло время звонка Славы перед вторым 24/7"
            if on_foot:
                return ("АЗС · жду задание купить канистру" if self.call_done else
                        "АЗС · стою у машины до конца разговора со Славой")
        if stage == "canister" and not self.can_buy:
            if self.task_seen and now < self.deadline:
                return "АЗС · жду окончания разговора со Славой"
            return "АЗС · нет подтверждения трёх реплик Славы перед покупкой канистры"
