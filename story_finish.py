"""Slava's final award, adapted from RakSAMP story_finish and story_progress."""
import re

from story_guard import task_key


# This case can also be bought for BC. Opening it requires both a new training
# grant and one owned copy in the menu reached through the tutorial card.
TRAINING_CASE = 2
GRANT = "вы получили награду за прохождение этапа обучения: 1. кейс 'бомжа'"
FINAL = re.compile(r"вы получили награду за прохождение обучения: "
                   r"1\. ([0-9]{1,3}(?:\.[0-9]{3}){0,2}) рублей 2\. ([0-9]{1,4}) ед\. опыта "
                   r"3\. права категории [bв] на ([0-9]{1,3}) дня 4\. купон [xх]2 на ([0-9]{1,3}) дней")

STATUS = {
    "grant": "получено окно выдачи учебного кейса",
    "wait_prompt": "жду задания получить подарок",
    "wait_gift": "жду страницу с четырьмя карточками",
    "gift": "доступна карточка подарка",
    "wait_card": "жду подтверждения карточки подарка",
    "wait_popup": "жду окно сезонного билета",
    "close_popup": "получено окно сезонного билета",
    "wait_menu": "жду список принадлежащих игроку кейсов",
    "open": "подтверждён один учебный кейс",
    "wait_preview": "жду результат открытия учебного кейса",
    "collect": "подтверждён один приз",
    "wait_debit": "жду списание одного кейса",
    "close_case": "списание кейса подтверждено",
    "wait_hint": "жду подсказку о награде",
    "hint": "читаю подсказку о награде",
    "wait_final": "жду итоговую награду за обучение",
    "final": "получено окно награды за обучение",
    "wait_credit": "сверяю уведомления о деньгах и опыте с балансом",
    "verified": "баланс и уведомления о деньгах и опыте совпали",
    "blocked": "ответ игры не подтверждён, действия остановлены",
}


def free(data):
    return (not any(data.get(k) for k in ("paid", "premium", "donate", "disabled"))
            and data.get("currency", "RUB_GAME") == "RUB_GAME"
            and data.get("available", True) and data.get("enabled", True)
            and all(type(data[k]) is int and data[k] == 0 for k in ("price", "cost", "total") if k in data))


def owned_count(rows):
    if not isinstance(rows, list):
        return None
    counts = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        key, count = row.get("id"), row.get("cot")
        if (type(key) is not int or type(count) is not int or key <= 0 or count < 0
                or key in counts or (key != TRAINING_CASE and count)
                or (key == TRAINING_CASE and not free(row))):
            return None
        counts[key] = count
    return counts.get(TRAINING_CASE)


class Finish:
    """Own the native gift interfaces once the post-mine grant appears."""

    def __init__(self):
        self.task = None
        self.left_mine = False
        self.stage = None
        self.dialog = None
        self.prizes = None
        self.balance = None
        self.money = None
        self.due = None
        self.report = {}
        self.notices = {}
        self.notified = False

    @property
    def active(self):
        # A failed request must also suppress the generic gift handler.
        return self.stage is not None

    def snapshot(self):
        return {"stage": self.stage, **self.report, **self.notices} if self.active else {}

    def quest(self, stage):
        if self.task == stage:
            return
        self.task = stage
        if stage == "exit_mine":
            self.left_mine = True
        if self.stage == "wait_prompt" and stage == "gift":
            self.stage = "wait_gift"
        elif self.active and self.stage not in ("wait_credit", "verified"):
            self.stage = "blocked"

    def shown(self, dialog_id, style, title, info, button1, button2):
        if self.stage not in (None, "wait_final"):
            return
        if (type(dialog_id) is not int or not 0 <= dialog_id < 65535 or style != 0
                or task_key(title) != "награда" or task_key(button1) != "отлично" or button2):
            return
        body = task_key(info)
        if self.stage is None and self.left_mine and self.task == "return_final" and body == GRANT:
            self.stage = "grant"
        elif self.stage == "wait_final" and (match := FINAL.fullmatch(body)):
            self.report.update(award_rubles=int(match[1].replace(".", "")), award_xp=int(match[2]),
                               license_days=int(match[3]), coupon_days=int(match[4]))
            self.stage = "final"
        else:
            return
        self.dialog = dict(dialog_id=dialog_id, dialog_style=style, dialog_title=title, dialog_info=info,
                           dialog_button1=button1, dialog_button2=button2)

    def ui(self, interface, data, now):
        if not self.active or not isinstance(data, dict):
            return
        if interface == 13 and data.get("o") == 1 and not data.get("c"):
            self._notice(task_key(data.get("i")))
        elif self.task != "gift":
            return
        elif interface == 127 and self.stage in ("wait_gift", "gift"):
            cards = data.get("cdata")
            if (data.get("o") != 1 or data.get("c") or not free(data)
                    or data.get("pg") != 1 or data.get("tab") != 1
                    or not isinstance(cards, list) or len(cards) != 4
                    or not all(isinstance(row, dict) and type(row.get("id")) is int for row in cards)
                    or [row["id"] for row in cards] != [1, 2, 3, 4]
                    or type(cards[-1].get("n")) is not int or cards[-1] != {"id": 4, "n": 1}):
                self.stage = "blocked"
            else:
                self.stage = "gift"
        elif interface == 127 and self.stage == "wait_card" and data.get("cmd") == 4:
            if (data.get("pg"), data.get("id")) == (1, 4):
                self.stage = "wait_popup"
        elif interface == 128 and self.stage in ("wait_popup", "close_popup"):
            if (data.get("o") == 1 and not data.get("c")
                    and task_key(data.get("tit")) == "сезонный билет гонщика"):
                self.stage = "close_popup"
            elif self.stage == "close_popup":
                self.stage = "blocked"
        elif interface == 73:
            self._cases(data)
        elif interface == 87 and self.stage in ("wait_hint", "hint"):
            if data.get("o") == 1 and data.get("id") == 3 and not data.get("c"):
                if self.due is None:
                    self.due = now + 3
                self.stage = "hint"
            elif data.get("c") == 1 and data.get("id", 3) == 3:
                self.stage = "wait_final"
            else:
                self.stage = "blocked"

    def _cases(self, data):
        if self.stage in ("wait_menu", "open"):
            if (data.get("t") != 1 or data.get("o") != 1 or data.get("c") or not free(data)
                    or type(data.get("cs")) is not int or data["cs"] != TRAINING_CASE
                    or owned_count(data.get("cc")) != 1
                    or type(data.get("bc")) is not int or data["bc"] < 0):
                self.stage = "blocked"
                return
            self.balance = data["bc"]
            self.stage = "open"
        elif self.stage in ("wait_preview", "collect", "wait_debit"):
            if (data.get("c") or not free(data)
                    or ("bc" in data and (type(data["bc"]) is not int or data["bc"] != self.balance))):
                self.stage = "blocked"
            elif self.stage in ("wait_preview", "collect") and data.get("t") == 2:
                prizes = data.get("pr")
                if (data.get("s") != 1 or data.get("bc") != self.balance or not isinstance(prizes, list)
                        or len(prizes) != 1 or type(prizes[0]) is not int or prizes[0] <= 0
                        or (self.prizes is not None and prizes != self.prizes)):
                    self.stage = "blocked"
                    return
                self.prizes = list(prizes)
                self.stage = "collect"
            elif self.stage == "wait_debit" and data.get("t") == 3:
                if data.get("s") == 1 and owned_count(data.get("cc")) == 0:
                    self.report["owned_case_used"] = True
                    self.stage = "close_case"
                else:
                    self.stage = "blocked"
            elif self.stage == "collect":
                self.stage = "blocked"

    def _notice(self, line):
        if not self.prizes:
            return
        if line == "награды получены в 'добычу'":
            self.notified = True
        elif self.notified:
            for key, pattern in (
                ("rubles", r"вы получили ([0-9]{1,10}) рублей"),
                ("level", r"получен ([0-9]{1,4}) уровень!"),
                ("xp", r"получено ([0-9]{1,10}) ед\. опыта"),
            ):
                match = re.fullmatch(pattern, line)
                if match:
                    self.notices.setdefault(key, int(match[1]))

    def verify(self, api):
        """Passive check, also safe after the game has finished the tutorial."""
        if self.stage == "wait_credit":
            current = api.getbotmoney()
            if type(current) is int:
                difference = current - self.money
                if (difference > 0 and difference == self.report["award_rubles"]
                        and self.notices.get("rubles") == difference and self.notices.get("xp") == self.report["award_xp"]):
                    self.report["verified_money_delta"] = difference
                    self.stage = "verified"
        return self.stage == "verified"

    def tick(self, api, now):
        if not self.active:
            return
        self.verify(api)
        stage = self.stage
        if (stage in ("grant", "gift", "close_popup", "open", "collect", "close_case", "final")
                or (stage == "hint" and now >= self.due)):
            if not api.is_connected():
                return "Подарок · жду подключения"
            if stage in ("grant", "final"):
                current = api.GetDialog()
                if not isinstance(current, dict) or any(current.get(k) != v for k, v in self.dialog.items()):
                    return "Подарок · жду подтверждения окна награды"
                if stage == "final":
                    self.money = api.getbotmoney()
                    if type(self.money) is not int:
                        return "Подарок · жду игровой баланс"
            if self.stage != stage:
                return "Подарок · окно изменилось"
            try:
                if not self._send(api, stage):
                    self.stage = "blocked"
            except Exception:
                self.stage = "blocked"
                raise
        return "Подарок · " + STATUS[self.stage]

    def _send(self, api, stage):
        # Advance before calling the engine. A reply can arrive synchronously.
        if stage in ("grant", "final"):
            self.stage = "wait_prompt" if stage == "grant" else "wait_credit"
            return api.SendDialogResponse(r=1, i="")
        if stage == "gift":
            self.stage = "wait_card"
            return api.session.send_json(127, dict(cmd=4, pg=1, id=4), packet_name="interface_tutorial_gift")
        if stage == "close_popup":
            self.stage = "wait_menu"
            return api.session.send_json(128, dict(c=1), packet_name="interface_tutorial_gift_close")
        if stage == "open":
            self.stage = "wait_preview"
            return api.CaseOpen(TRAINING_CASE, skip_animation=False)
        if stage == "collect":
            self.stage = "wait_debit"
            return api.CaseCollectReward(self.prizes)
        if stage == "close_case":
            self.stage = "wait_hint"
            return api.CaseMenuClose()
        if stage == "hint":
            self.stage = "wait_final"
            return api.session.send_json(87, dict(c=1), packet_name="interface_tutorial_hint_close")
        return False
