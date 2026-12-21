"""The first 24/7 inventory exchange, adapted from blackhubadmin-pixel/raksamp."""
import math
import time

MEDKIT_ID = 22
MEDKIT_HOLD = 1.8
MEDKIT_EXIT_DELAY = 5 * 60
INVENTORY_WAIT = 10.0


def packed_medkit(items):
    """Read type, count and slot from each five-field record. Metadata is opaque."""
    if not isinstance(items, list) or not items or len(items) % 5:
        return None
    found = None
    occupied = set()
    for i in range(0, len(items), 5):
        kind, count, slot = items[i:i + 3]
        if type(kind) is not int or type(count) is not int or count < 0:
            return None
        if not count:
            continue
        if type(slot) is not int or not 0 <= slot < 256 or slot in occupied:
            return None
        occupied.add(slot)
        if kind == MEDKIT_ID:
            if found is not None:
                return None
            found = MEDKIT_ID, slot
    return found


def read_health(api):
    """HP is optional telemetry. A missing reading must never trigger another use."""
    try:
        hp = api.getbothealth()
    except (AttributeError, TypeError, ValueError, RuntimeError, OSError):
        return None
    return hp if type(hp) in (int, float) and 0 <= hp <= 100 else None


class MedkitPress:
    """The hold is local. Only the final choice goes to interface 33."""
    def __init__(self, items, match, received_at=None):
        self.items = items
        self.match = match
        self.due = (time.monotonic() if received_at is None else received_at) + MEDKIT_HOLD
        self.status = f"Аптечка · удерживаю слот {match[1]} для выбора «Использовать»"

    def send(self, api):
        item, slot = self.match
        if item == MEDKIT_ID:
            # PyRakBR inventory_action uses the generic interface_sync delivery
            # profile. The recording uses a dedicated reliable message instead.
            return bool(api.session.send_json(
                33, {"ga": MEDKIT_ID, "os": slot, "s": slot, "t": 19},
                packet_name="interface_medkit_use"))
        # Retain support for explicitly named or configured custom items.
        actions = getattr(api, "INVENTORY_ITEM_ACTIONS", None)
        if not isinstance(actions, dict) or actions.get(19) != "use_item":
            return False
        return api.inventory_action(item, 19, position=slot)


class MedkitUse:
    """Track a single use request independently of the heal notice and exit task."""
    def __init__(self, slot, before):
        self.slot = slot
        self.before = before
        self.after = None
        self.requested_at = time.monotonic()
        self.notice = False
        self.advanced = False
        self.exit_after = None
        self.close_sent = False
        self.close_error = False
        self.close_confirmed = False

    @property
    def ready_to_exit(self):
        return (self.advanced and self.close_sent and (self.close_confirmed or not self.close_error)
                and self.exit_after is not None and time.monotonic() >= self.exit_after)

    def close_inventory(self, api):
        if self.close_sent:
            return
        self.close_sent = True
        try:
            ok = api.session.send_json(33, {"t": 16}, packet_name="interface_inventory_close")
        except Exception:
            ok = False
        self.close_error = not ok

    def observe(self, api, stage, notice):
        if stage not in ("medkit_use", "exit_shop"):
            return
        self.notice = self.notice or notice
        self.advanced = self.advanced or stage == "exit_shop"
        # A late quest, duplicate notice or inventory close must not reset the wait.
        if self.exit_after is None and (self.notice or self.advanced):
            self.exit_after = time.monotonic() + MEDKIT_EXIT_DELAY
        hp = read_health(api)
        if hp is not None:
            self.after = hp

    def describe(self):
        result = [f"Аптечка · слот {self.slot}"]
        if self.notice:
            result.append("игра подтвердила применение")
        now = time.monotonic()
        if self.exit_after is not None and now < self.exit_after:
            minutes, seconds = divmod(math.ceil(self.exit_after - now), 60)
            result.append(f"до выхода из 24/7 · {minutes:02d}:{seconds:02d}")
        if self.close_confirmed:
            result.append("игра подтвердила закрытие инвентаря")
        elif self.close_error:
            result.append("не удалось закрыть инвентарь")
        elif self.close_sent:
            result.append("отправлено закрытие инвентаря")
        if self.advanced:
            result.append("получено задание на выход")
        elif not self.notice and now - self.requested_at >= INVENTORY_WAIT:
            result.append("задание не сменилось, повтор отключён")
        else:
            result.append("жду смены задания")
        if self.before is not None and self.after is not None:
            result.append(f"HP {self.before:g} → {self.after:g}")
        return " · ".join(result)
