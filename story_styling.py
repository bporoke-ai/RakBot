"""Native tutorial palette and Slava's timed lines from the RakSAMP reference."""
import math

from story_gps import point
from story_guard import task_key

GARAGE = (2314.316650390625, -2607.40625, 20.975709915161133)
# The recorded black preset is quoted at zero. Field m on opening is the balance.
BLACK = "FF000000"
# These five calls follow the garage. The two boarding captions are identical
# on screen, but StoryGuard distinguishes the two conversations by stage.
LATE_LINES = {
    "leave_fuel": ("алло! ну что, на месте?", "тогда канистру прикупи", "а, и ремонтный набор не забудь"),
    "enter_second_car": ("алло! слушай, а как у тебя с деньгами?", "вот что, если хочешь заработать"),
    "drive_arzamas": ("алло! там на шахте мой приятель работает", "если что, он тебя всегда пристроит",
                      "хороший бригадир"),
    "exit_mine": ("алло! ну как, ручонки с коленками", "ладно, возвращайся"),
    "enter_return_car": ("алло! учти, что работы у нас разной много", "да и где потратить заработанное",
                         "хочешь тебе — машина"),
}
# Short versions in the original RakBot recording occupy the same positions.
SHORT_LINES = {
    ("leave_fuel", 0): "ну что, на месте? и даже толкать не пришлось",
    ("leave_fuel", 2): "и ремонтный набор не забудь",
    ("enter_second_car", 0): "слушай, а как у тебя с деньгами?",
    ("enter_second_car", 1): "если хочешь заработать",
}
LINES = {
    "drive_shop": ("аккуратней там за рулем",),
    "exit_shop": ("алло! ну что там, жить будешь?", "слушай, раз уж я тебе свою",
                  "сгоняй в сервис и освежи ей краску"),
    "drive_style": ("цвет посолидней подбери", "мокрый асфальт", "у молодежи модный"),
    "after_paint": ("алло! блин, я же совсем забыл!", "там в 'ласточке' бензина", "срочно езжай на заправку"),
    **LATE_LINES,
}


def line_duration(stage, index, data):
    lines = LINES.get(stage, ())
    text = task_key(data.get("t"))
    seconds = data.get("d")
    if not (0 <= index < len(lines) and type(seconds) in (int, float) and 0 < seconds <= 60):
        return None
    if stage in LATE_LINES:
        short = SHORT_LINES.get((stage, index))
        if seconds <= 15 and (text.startswith("дядя слава: " + lines[index])
                              or (short and text.startswith("дядя слава: " + short))):
            return seconds
    elif text.startswith("дядя слава:") and lines[index] in text:
        return seconds


def free_option(row):
    return (isinstance(row, dict) and row.get("currency", "RUB_GAME") == "RUB_GAME"
            and not any(row.get(k) for k in ("paid", "premium", "donate", "disabled"))
            and row.get("available", True) and row.get("enabled", True)
            and all(str(row[k]).strip() in ("0", "0.0") for k in ("price", "cost", "total") if k in row))


def black_available(data):
    if not free_option(data):
        return False
    if "colors" not in data:
        return True
    colors = data["colors"]
    if not isinstance(colors, list):
        return False
    black = [c for c in colors if isinstance(c, dict)
             and (c.get("rgb") == [0, 0, 0] or c.get("argb") == BLACK)]
    return len(black) == 1 and free_option(black[0])


class TutorialGarage:
    def __init__(self):
        self.arrived = False
        self.opened = None
        self.blocked = self.sent = self.closed = self.failed = False

    def progress(self, data, position, driver):
        pos = point(position)
        if (driver and pos and math.dist(pos, GARAGE) <= 35 and data.get("o") == 1
                and not data.get("c") and not data.get("k") and data.get("t") == 3 and data.get("s") == -1
                and data.get("b") == 0 and task_key(data.get("i")).rstrip(".") == "прогресс сохранен"):
            self.arrived = True

    def palette(self, data, now):
        if not self.arrived:
            return
        if data.get("c") == 1 or data.get("o") == 0 or data.get("open") is False:
            self.opened = None
            self.closed = self.sent
        elif not self.sent:
            # A new full opening can replace a rejected quote. A partial
            # update can block a purchase but cannot clear that rejection.
            if data.get("o") == 1 and (self.opened is None or self.blocked):
                self.opened = now
                self.blocked = False
            if self.opened is not None and (not black_available(data)
                                            or not black_available(data.get("menu", {}))):
                self.blocked = True

    def tick(self, api, now, current):
        if self.failed:
            return "Стайлинг · движок отклонил покраску, повтор отключён"
        if self.closed:
            return ("Стайлинг · меню закрыто, жду выезда" if api.getbotinterior() != 0
                    else "Стайлинг · жду звонка или следующего задания")
        if self.sent:
            return "Стайлинг · запрос отправлен, жду закрытия палитры игрой"
        opened = self.opened
        if opened is None:
            return "Стайлинг · жду открытия палитры"
        if self.blocked:
            return "Стайлинг · цена или доступность чёрного цвета не подтверждена"
        if api.getbotinterior() != 1 or now < opened + 2.6 or api.getbottargetposition() is not None:
            return "Стайлинг · жду загрузки гаража и остановки"
        # Reading the live interior can overlap a close or a quest change.
        if not api.is_connected() or not current() or self.opened != opened or self.blocked:
            return "Стайлинг · палитра изменилась"
        # Selection and confirmation are a single action on interface 28.
        self.sent = True
        try:
            self.failed = not api.session.send_json(28, {"d": BLACK, "m": 0, "t": 1},
                                                    packet_name="interface_tutorial_paint")
        except Exception:
            self.failed = True
            raise
        return ("Стайлинг · движок отклонил покраску, повтор отключён" if self.failed else
                "Стайлинг · запрос отправлен, жду закрытия палитры игрой")
