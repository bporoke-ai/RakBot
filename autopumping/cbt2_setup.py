"""Automated CBT2 post-spawn VIP Silver 365d purchase and Level 3 progression.

Protocol verified against official Android client `com.br.cbt2` (build 1630),
`client-jsons.zip` (`donateShop/vip.json`, `cases.json`, `awards.json`), and
PyRakBR (`samp/interfaces.py`, `samp/interface_parsers.py`, `samp/interface_builders.py`):

1. VIP Silver 365 days (`3 099 BC`):
   - `/donate` -> opens `Donate2` (`interface_id = 127`)
   - `127 <- {"cmd": 6, "pg": 6, "vid": 1}` (`pageId=6`, `VIP Silver id=1`)
     -> opens `InformationDialog` (`interface_id = 108`)
   - `108 <- {"b": 1, "optionId": 4, "spec": 5}` (`8760h = 365d`, `package id=5`)
     -> opens `Congratulate` (`interface_id = 128`) and places `VIP-Silver на 365 дн.` in `/reward`
   - `128 <- {"c": 2}` -> closes `Donate2` and opens `BpRewards` (`interface_id = 74`)
   - `74  <- {"t": 4, "id": <reward_id>, "s": 1}` -> claims `VIP-Silver на 365 дн.`

2. Level 3 progression via «Кейс Бомжа» (`case_id = 2`, `100 BC`) + `/reward`:
   - `73  <- {"t": 2, "cs": 2, "type": 1}` (`CaseOpen`, skip animation; fallback `type: 0`)
   - `73  -> {"t": 2, "pr": [<prize_id>, ...]}` (`5 = 8 EXP`, `14 = 12 EXP` in `cases.json`)
   - `73  <- {"t": 3, "bt1": [<prize_id>, ...]}` (`CaseCollectReward` into «Добыча»)
   - `/reward` (`74`) -> claim ONLY `EXP` (and `VIP-Silver 365d` if pending) until `score >= 3`
   - Cleanly close `73` (`{"t": 4, "d": 1}`), `127` (`{"c": 1}`), and `74` (`{"c": 1}`).
"""
from __future__ import annotations

from collections import deque
import fcntl
import json
import re
import threading
import time
from pathlib import Path

import brversion

INTERFACE_NOTIFICATION = 13
INTERFACE_HUD = 20
INTERFACE_DONATE_LEGACY = 22
INTERFACE_CHAT = 29
INTERFACE_QUEST = 39
INTERFACE_CALL_NOTIFICATION = 65
INTERFACE_CASES = 73
INTERFACE_REWARD = 74
INTERFACE_CINEMATIC = 76
INTERFACE_QUEUE = 94
INTERFACE_INFO_DIALOG = 108
INTERFACE_SUBTITLE = 114
INTERFACE_NEWS_HUB = 116
INTERFACE_DONATE2 = 127
INTERFACE_CONGRATULATE = 128

PASSIVE_HUD_INTERFACES = frozenset({
    INTERFACE_NOTIFICATION,
    INTERFACE_HUD,
    INTERFACE_CHAT,
    INTERFACE_QUEST,
    INTERFACE_CALL_NOTIFICATION,
    INTERFACE_CINEMATIC,
    INTERFACE_QUEUE,
    INTERFACE_SUBTITLE,
})

TARGET_LEVEL = 3
BUM_CASE_ID = 2
BUM_CASE_COST_BC = 100
DEFAULT_MAX_CASES = 200

# «КЕЙС: СЕРДЦЕ ПРАЗДНИКА» (`CASE: HEART OF THE HOLIDAY`, `cases.json` id=40):
# - Single open (`900 BC`; on live CBT2 `type: 1` is `skip_animation=True` 1x, returning `len(pr) == 1`)
# - x10 open (`8550 BC` 1st open with -5% sale discount, `9000 BC` subsequent x10 opens, returning `len(pr) >= 2`)
# - Target vehicle drop in `cases[id=40].awards[27]`: `id = 28` (`DODGE SRT TOMAHAWK` / `S-RT Stormhawk`,
#   `internalId = 28814`, `modelId = 603`, `subcount = 302`, unique `priceSprayed = 700`)
HOLIDAY_HEART_CASE_ID = 40
HOLIDAY_CASE_X10_DISCOUNT_BC = 8550
HOLIDAY_CASE_X10_FULL_BC = 9000
HOLIDAY_CASE_X1_BC = 900
DODGE_TOMAHAWK_INTERNAL_ID = 28814

_DODGE_TOMAHAWK_NAME_MARKERS: tuple[str, ...] = (
    "tomahawk",
    "stormhawk",
    "томагавк",
    "штормхок",
    "штормхавк",
    "s-rt",
    "dodge srt",
    "додж срт",
    "veh_28814",
)

_NON_DODGE_REWARD_MARKERS: tuple[str, ...] = (
    "tesla",
    "electra",
    "audi",
    "aura road",
    "mercedes",
    "multibus",
    "bmw",
    "boomer",
    "toyota",
    "camry",
    "camrita",
    "land cruiser",
    "lc 200",
    "kia",
    "elegant",
    "subaru",
    "syberia",
    "jeep",
    "rangler",
    "range rover",
    "rangelander",
    "ford",
    "forte",
    "monster",
    "vip",
    "вип",
    "exp",
    "опыт",
    "black coin",
    "gifts",
    "подар",
    "руб",
    "пыль",
)
EXP_FOR_LEVEL_2 = 8
EXP_FOR_LEVEL_3 = 20

# `cases.json` -> `id = 2` (`BUM CASE` / «Кейс Бомжа»):
#   award id 5  -> "8 EXP"  (type=1, count=8)
#   award id 14 -> "12 EXP" (type=1, count=12)
BUM_CASE_EXP_AWARDS = {5: 8, 14: 12}

DONATE2_SELECT_VIP_SILVER = {"cmd": 6, "pg": 6, "vid": 1}
INFO_DIALOG_CONFIRM_VIP_365 = {"b": 1, "optionId": 4, "spec": 5}
INFO_DIALOG_CANCEL_VIP_365 = {"b": 0, "optionId": 4, "spec": 5}
CONGRATULATE_TO_REWARDS = {"c": 2}
NEWS_HUB_CLOSE = {"cmd": 7}
CASE_OPEN_BUM = {"t": 2, "cs": BUM_CASE_ID, "type": 1}
CASE_MENU_CLOSE = {"t": 4, "d": 1}
CLOSE_JSON = {"c": 1}

STAGE_LABELS: dict[str, str] = {
    "idle": "Ожидание спавна и пропуска обучения Дяди Славы",
    "wait_score": "Проверка начального уровня персонажа",
    "initial_reward_open": "Открытие начального /reward (74)",
    "initial_reward_claim": "Проверка наград в начальном /reward (74)",
    "vip_open_donate": "Открытие /donate (127) для покупки VIP",
    "vip_select_silver": "Выбор VIP Silver в /donate (127)",
    "vip_confirm_365": "Подтверждение покупки VIP Silver 365д (108)",
    "vip_to_rewards": "Переход из окна поздравления (128) в /reward (74)",
    "vip_wait_rewards_fallback": "Резервная проверка /reward (74) после покупки VIP",
    "vip_claim_reward": "Активация VIP Silver 365д в /reward (74)",
    "case_open_donate": "Открытие /donate (127) перед разделом «Кейсы»",
    "case_unlock": "Переход из /donate (127) в меню «Кейсы» (73)",
    "case_open_spin": "Открытие «Кейса Бомжа» (73, cs=2)",
    "case_collect": "Отправка приза кейса в «Добычу» (73)",
    "holiday_reward_prepare": "Закрытие меню кейсов и сверка остатка BC (127)",
    "holiday_reward_open": "Проверка призов в /reward (74, без забора)",
    "reward_sweep_prepare": "Закрытие меню кейсов/доната перед /reward",
    "reward_sweep_open": "Открытие /reward (74) для забора EXP",
    "reward_sweep_claim": "Забор наград EXP в /reward (74)",
    "post_reward_score_check": "Проверка обновления уровня после забора EXP",
    "done": "Автопрокачка успешно завершена",
    "partial": "Автопрокачка завершена частично / остановлена на сбое",
    "disabled": "Автопрокачка выключена",
}


def stage_label(state: str | None, goal: str | None = None) -> str:
    if not state:
        return "неизвестно"
    if str(state) == "case_open_spin" and goal == "holiday_dodge":
        return "Открытие праздничного кейса (73)"
    return STAGE_LABELS.get(str(state), str(state))


# Candidate commands to transition from `/donate` (Donate2, screenId=127) to `Cases` (screenId=73):
# - Top navigation bar «Кейсы» (`Donate2/TopNavigation.Currency.xaml`: Магазин | Black Pass | Кейсы)
# - Main page `casesOffer` card (`donateShop/pages/page-special.json`:
#   pageId=1, itemId=3, shopAwardId=493 -> awardId=4, internalId=40)
# - Direct `Cases` (73) / `DonateMenu` (22) open requests sent while `PlayerInDonate` (`127`) is active
DONATE2_OPEN_CASES_CANDIDATES: tuple[dict, ...] = (
    # Tier 1: TopNavigation close/transition codes (`128 {"c":2}` -> BpRewards; `127 {"c":1}` -> Close),
    # live-confirmed `cmd=3` handler with Donate2 `item`/`tab`/`t`/`tid` keys (wakes in ~100ms if `s:0`),
    # and direct Cases (73) open while Donate2 (127) is active on the server
    {"c": 3},
    {"c": 2},
    {"c": 4},
    {"cmd": 3, "pg": 1, "item": 3},
    {"cmd": 3, "pg": 1, "iid": 3},
    {"cmd": 3, "item": 3},
    {"cmd": 3, "tab": 2},
    {"cmd": 3, "tab": 3},
    {"cmd": 3, "tid": 2},
    {"cmd": 3, "tid": 3},
    {"cmd": 3, "t": 2},
    {"cmd": 3, "t": 3},
    {"cmd": 3, "id": 2},
    {"cmd": 3, "s": 2},
    {"cmd": 3, "s": 3},
    {"cmd": 3, "cid": 40},
    {"cmd": 3, "pg": 9},
    {"_iface": INTERFACE_CASES, "t": 1},
    {"_iface": INTERFACE_CASES, "o": 1},
    {"_iface": INTERFACE_CASES, "t": 0},
    # Tier 2: Unprobed Donate2 command IDs (after cmd=6 VIP, cmd=10 uid-check, cmd=11..12 service checks)
    {"cmd": 13},
    {"cmd": 14},
    {"cmd": 15},
    {"cmd": 16},
    {"cmd": 17},
    {"cmd": 18},
    {"cmd": 19},
    {"cmd": 20},
    {"cmd": 21},
    {"cmd": 22},
    {"cmd": 23},
    {"cmd": 24},
    {"cmd": 25},
    {"cmd": 0},
    # Tier 3: Main page (`pg=1`) `casesOffer` card (`itemId=3`, `shopAwardId=493`, `internalId=40`)
    # using Donate2's `item` / `iid` keys (from `127` open JSON `"item":0,"pg":1`) & untested even `cmd`s
    {"cmd": 2, "pg": 1, "item": 3},
    {"cmd": 2, "pg": 1, "id": 3},
    {"cmd": 2, "pg": 1, "iid": 3},
    {"cmd": 1, "pg": 1, "item": 3},
    {"cmd": 1, "pg": 1, "iid": 3},
    {"cmd": 4, "pg": 1, "item": 3},
    {"cmd": 4, "pg": 1, "id": 3},
    {"cmd": 4, "pg": 1, "iid": 3},
    {"cmd": 5, "pg": 1, "item": 3},
    {"cmd": 5, "pg": 1, "iid": 3},
    {"cmd": 7, "pg": 1, "item": 3},
    {"cmd": 7, "pg": 1, "iid": 3},
    {"cmd": 8, "pg": 1, "item": 3},
    {"cmd": 8, "pg": 1, "id": 3},
    {"cmd": 8, "pg": 1, "iid": 3},
    {"cmd": 9, "pg": 1, "item": 3},
    {"cmd": 9, "pg": 1, "id": 3},
    {"cmd": 11, "pg": 1, "item": 3},
    {"cmd": 12, "pg": 1, "item": 3},
    {"cmd": 13, "pg": 1, "item": 3},
    {"cmd": 14, "pg": 1, "item": 3},
    {"cmd": 4, "pg": 1, "cid": 40},
    {"cmd": 2, "pg": 1, "cid": 40},
    {"cmd": 4, "pg": 1, "aid": 493},
    {"cmd": 2, "pg": 1, "aid": 493},
    # Tier 4: Top-bar `SwitchTab` (`Магазин | Black Pass | Кейсы`) parameter variants on other cmds
    {"cmd": 1, "t": 2},
    {"cmd": 1, "t": 3},
    {"cmd": 2, "t": 2},
    {"cmd": 2, "t": 3},
    {"cmd": 4, "tab": 2},
    {"cmd": 4, "tab": 3},
    {"cmd": 4, "t": 2},
    {"cmd": 4, "t": 3},
    {"cmd": 5, "tab": 2},
    {"cmd": 5, "tab": 3},
    {"cmd": 5, "t": 2},
    {"cmd": 5, "t": 3},
    {"cmd": 7, "tab": 2},
    {"cmd": 7, "tab": 3},
    {"cmd": 7, "t": 2},
    {"cmd": 7, "t": 3},
    {"cmd": 8, "tab": 2},
    {"cmd": 8, "tab": 3},
    {"cmd": 8, "t": 2},
    {"cmd": 8, "t": 3},
    {"cmd": 13, "tab": 2},
    {"cmd": 13, "tab": 3},
    {"cmd": 14, "tab": 2},
    {"cmd": 14, "tab": 3},
    # Tier 5: Virtual page 9 & legacy DonateMenu (22) while `/donate` is active
    {"cmd": 1, "pg": 9},
    {"_iface": INTERFACE_DONATE_LEGACY, "t": 1},
    {"_iface": INTERFACE_DONATE_LEGACY, "t": 4},
    {"_iface": INTERFACE_DONATE_LEGACY, "t": 5},
)

_CACHE_LOCK = threading.Lock()
_CACHED_CASE_UNLOCK_PAYLOAD: dict | None = None
_CACHED_CASE_SPIN_TYPE: int | None = None


def reset_protocol_caches(data_dir: Path | None = None) -> None:
    """Clear learned Donate2->Cases and spin-type caches (used by tests)."""
    global _CACHED_CASE_UNLOCK_PAYLOAD, _CACHED_CASE_SPIN_TYPE
    with _CACHE_LOCK:
        _CACHED_CASE_UNLOCK_PAYLOAD = None
        _CACHED_CASE_SPIN_TYPE = None
    if data_dir is not None:
        try:
            (Path(data_dir) / "cbt2_protocol_cache.json").unlink(missing_ok=True)
        except OSError:
            pass


def _load_disk_protocol_cache(data_dir: Path | None) -> None:
    global _CACHED_CASE_UNLOCK_PAYLOAD, _CACHED_CASE_SPIN_TYPE
    if data_dir is None:
        return
    path = Path(data_dir) / "cbt2_protocol_cache.json"
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return
    with _CACHE_LOCK:
        disk_unlock = raw.get("case_unlock_payload")
        if isinstance(disk_unlock, dict) and disk_unlock != _CACHED_CASE_UNLOCK_PAYLOAD:
            _CACHED_CASE_UNLOCK_PAYLOAD = dict(disk_unlock)
        disk_spin_type = raw.get("case_spin_type")
        if disk_spin_type in (0, 1) and disk_spin_type != _CACHED_CASE_SPIN_TYPE:
            _CACHED_CASE_SPIN_TYPE = int(disk_spin_type)


def _save_disk_protocol_cache(data_dir: Path | None) -> None:
    if data_dir is None:
        return
    with _CACHE_LOCK:
        payload = dict(_CACHED_CASE_UNLOCK_PAYLOAD) if _CACHED_CASE_UNLOCK_PAYLOAD is not None else None
        spin_type = _CACHED_CASE_SPIN_TYPE
    if payload is None and spin_type is None:
        return
    try:
        folder = Path(data_dir)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = folder / "cbt2_protocol_cache.json"
        tmp = target.with_suffix(".tmp")
        body = {}
        if payload is not None:
            body["case_unlock_payload"] = payload
        if spin_type is not None:
            body["case_spin_type"] = int(spin_type)
        tmp.write_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(target)
    except OSError:
        pass


def _get_cached_case_unlock_payload() -> dict | None:
    with _CACHE_LOCK:
        return dict(_CACHED_CASE_UNLOCK_PAYLOAD) if _CACHED_CASE_UNLOCK_PAYLOAD is not None else None


def _set_cached_case_unlock_payload(payload: dict, data_dir: Path | None = None) -> None:
    global _CACHED_CASE_UNLOCK_PAYLOAD
    with _CACHE_LOCK:
        _CACHED_CASE_UNLOCK_PAYLOAD = dict(payload)
    _save_disk_protocol_cache(data_dir)


def _get_cached_case_spin_type() -> int | None:
    with _CACHE_LOCK:
        return _CACHED_CASE_SPIN_TYPE


def _set_cached_case_spin_type(spin_type: int, data_dir: Path | None = None) -> None:
    global _CACHED_CASE_SPIN_TYPE
    with _CACHE_LOCK:
        _CACHED_CASE_SPIN_TYPE = int(spin_type)
    _save_disk_protocol_cache(data_dir)


_EXP_TOKEN_RE = re.compile(r"(?<![a-zа-яё])(?:exp|експ|эксп|опыт[а-яё]*)(?![a-zа-яё])", re.IGNORECASE)
_EXP_AMOUNT_RE = re.compile(r"(\d+)\s*(?:exp|експ|эксп|опыт)", re.IGNORECASE)
_LEVEL_TEXT_PATTERNS = (
    re.compile(r"получен\s+(\d+)\s+уров", re.IGNORECASE),
    re.compile(r"достигл[аи]?\s+(\d+)\s+уров", re.IGNORECASE),
    re.compile(r"уровень\s+повышен[^\d]{0,12}(\d+)", re.IGNORECASE),
    re.compile(r"ваш\s+уровень[^\d]{0,10}(\d+)", re.IGNORECASE),
)
_INSUFFICIENT_BC_MARKERS = (
    "недостаточно",
    "не хватает",
    "пополните счет",
    "пополните счёт",
    "мало bc",
    "мало black",
)
_TUTORIAL_BLOCK_MARKERS = (
    "прохождения обучения",
    "во время обучения",
    "обучения данная команда",
    "недоступна во время",
    "сначала завершите обучение",
)
_DIAGNOSTIC_CHAT_MARKERS = (
    "недостаточно",
    "не хватает",
    "пополните",
    "обучен",
    "команд",
    "недоступ",
    "ошибк",
    "подожд",
    "секунд",
    "уров",
    "exp",
    "опыт",
    "vip",
    "вип",
    "донат",
    "кейс",
    "наград",
    "добыч",
    "bc",
)
_PLAYER_CHAT_NOISE_PREFIXES = (
    "[vip]",
    "[platinum vip]",
    "[gold vip]",
    "[silver vip]",
    "[diamond vip]",
    "[bronze vip]",
    "[реклама]",
    "[объявление]",
    "объявление отредактировал",
    "объявление отправил",
    "[семья]",
    "[рация]",
    "[фракция]",
    "[эфир]",
    "[сми]",
)
_PLAYER_CHAT_SPEAKER_RE = re.compile(r"^(?:\[[^\]]{1,28}\]\s*)*[A-Za-z0-9_]{3,28}\[\d+\]:\s")


def _is_player_chat_noise(cleaned: str) -> bool:
    low = cleaned.lstrip().casefold()
    if low.startswith(_PLAYER_CHAT_NOISE_PREFIXES):
        return True
    if _PLAYER_CHAT_SPEAKER_RE.match(cleaned.lstrip()):
        return True
    return False
_NON_EXP_MARKERS = (
    "vip",
    "вип",
    "кейс",
    "case",
    "пыль",
    "dust",
    "руб",
    "rub",
    "валют",
    "транспорт",
    "скин",
    "аксессуар",
)
_OTHER_VIP_TIERS = ("gold", "голд", "золот", "platinum", "платин", "diamond", "алмаз")
_SHORT_VIP_MARKERS = ("7 дн", "7 days", "7дн", "3 дн", "3 days", "3дн", "1 дн", "1 day", "30 дн", "60 дн", "14 дн")
_COLOR_TAG_RE = re.compile(r"\{[0-9A-Fa-f]{6,8}\}")


def _compact_json(data, limit: int = 220) -> str:
    try:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        raw = str(data)
    return raw if len(raw) <= limit else (raw[:limit] + "…")


def _strip_color_tags(text: str) -> str:
    return " ".join(_COLOR_TAG_RE.sub("", str(text or "")).split())


def account_key(ip: str, port: int, nick: str) -> str:
    return f"{str(ip).strip()}:{int(port)}:{str(nick).strip().casefold()}"


def load_account_state(data_dir: Path, ip: str, port: int, nick: str) -> dict:
    path = Path(data_dir) / "cbt2_accounts.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    entry = raw.get(account_key(ip, port, nick))
    return dict(entry) if isinstance(entry, dict) else {}


def save_account_state(data_dir: Path, ip: str, port: int, nick: str, record: dict | None) -> None:
    folder = Path(data_dir)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / "cbt2_accounts.json"
    lock_path = folder / "cbt2_accounts.lock"
    key = account_key(ip, port, nick)
    lock_file = None
    try:
        try:
            lock_file = open(lock_path, "w", encoding="utf-8")
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        except OSError:
            lock_file = None
        data = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        if record is None:
            data.pop(key, None)
        else:
            data[key] = dict(record)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    finally:
        if lock_file is not None:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
                lock_file.close()
            except OSError:
                pass


def is_target_vip_reward(name: str, raw: dict | None = None, *, allow_unnumbered_silver: bool = False) -> bool:
    """Match ONLY 365-day Silver VIP (never Gold/Platinum or short 3d/7d case drops)."""
    text = " ".join(str(name or "").split()).casefold()
    if not text:
        return False
    if any(tier in text for tier in _OTHER_VIP_TIERS):
        return False
    if any(short in text for short in _SHORT_VIP_MARKERS):
        return False
    has_vip = "vip" in text or "вип" in text or (isinstance(raw, dict) and raw.get("type") == 9)
    has_silver = "silver" in text or "сильвер" in text or "серебр" in text
    if not (has_vip and has_silver):
        return False
    if "365" in text or "8760" in text or "год" in text or "year" in text:
        return True
    if allow_unnumbered_silver and not re.search(r"\b\d+\s*(?:дн|д\.|day|ч|h)\b", text):
        return True
    return False


def is_exp_reward(name: str, raw: dict | None = None) -> bool:
    """Match ONLY character EXP rewards (never vehicles, currency, VIP, cases, or dust)."""
    if isinstance(raw, dict) and raw.get("type") in (2, 3, 4, 5, 9, 11):
        return False
    text = " ".join(str(name or "").split()).casefold()
    if any(marker in text for marker in _NON_EXP_MARKERS):
        return False
    if isinstance(raw, dict) and raw.get("type") == 1:
        return True
    return bool(text and _EXP_TOKEN_RE.search(text))


def parse_exp_amount(name: str, raw: dict | None = None) -> int:
    if isinstance(raw, dict) and type(raw.get("count")) is int and raw["count"] > 0:
        return int(raw["count"])
    match = _EXP_AMOUNT_RE.search(str(name or ""))
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            pass
    return 0


def is_dodge_tomahawk_reward(name: str, raw: dict | None = None) -> bool:
    """Match a reward only by the Dodge's model ID or identifying name, never by spray price alone."""
    text = " ".join(str(name or "").split()).casefold()
    if text and any(marker in text for marker in _NON_DODGE_REWARD_MARKERS):
        return False
    if isinstance(raw, dict):
        for key in ("internalId", "modelid", "modelId", "veh_id"):
            val = raw.get(key)
            if not isinstance(val, bool) and val is not None:
                try:
                    if int(val) == DODGE_TOMAHAWK_INTERNAL_ID:
                        return True
                except (TypeError, ValueError):
                    pass
    return bool(text and any(marker in text for marker in _DODGE_TOMAHAWK_NAME_MARKERS))


def parse_reward_entries(data: dict) -> list[dict]:
    if not isinstance(data, dict):
        return []
    raw_items = data.get("pr")
    if isinstance(raw_items, dict):
        items = [raw_items]
    elif isinstance(raw_items, list):
        items = raw_items
    else:
        return []
    parsed = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rid = item.get("id")
        if isinstance(rid, bool):
            continue
        try:
            reward_id = int(rid)
        except (TypeError, ValueError):
            continue
        name = item.get("n")
        if not isinstance(name, str):
            name = str(item.get("name") or "")
        parsed.append({"id": reward_id, "name": name.strip(), "raw": item})
    return parsed


def extract_level_from_text(text: str) -> int | None:
    cleaned = str(text or "")
    for pattern in _LEVEL_TEXT_PATTERNS:
        match = pattern.search(cleaned)
        if match:
            try:
                lvl = int(match.group(1))
                if 1 <= lvl <= 200:
                    return lvl
            except ValueError:
                pass
    return None


class CBT2AutoSetup:
    """Non-blocking state machine driving CBT2 VIP Silver 365d + Level 3 setup with step-by-step diagnostics."""

    def __init__(self, ip: str, port: int, nick: str, *, mode: str, data_dir: Path,
                 note_fn=None, log_fn=None, target_level: int = TARGET_LEVEL,
                 max_cases: int = DEFAULT_MAX_CASES, auto_upgrade: bool = True,
                 keep_full_trace: bool = True, goal: str = "vip_level3"):
        self.ip = str(ip).strip()
        self.port = int(port)
        self.nick = str(nick).strip()
        self.mode = mode
        self.goal = str(goal or "vip_level3")
        self.data_dir = Path(data_dir)
        self._note = note_fn or (lambda _msg: None)
        self._log = log_fn or (lambda _msg: None)
        self.target_level = int(target_level)
        self.max_cases = int(max_cases)
        self.keep_full_trace = bool(keep_full_trace)
        self._lock = threading.RLock()
        self._created_mono = time.monotonic()

        self.is_cbt_server = bool(brversion.is_version_endpoint(self.ip, self.port))
        self.auto_upgrade = bool(auto_upgrade)
        self.enabled = bool(
            self.is_cbt_server and (self.auto_upgrade or self.goal == "holiday_dodge")
        )
        if self.enabled:
            _load_disk_protocol_cache(self.data_dir)
        saved = load_account_state(self.data_dir, self.ip, self.port, self.nick) if (
            self.enabled and mode == "existing" and self.goal != "holiday_dodge"
        ) else {}

        self.state = "idle" if self.enabled else "disabled"
        self.world_settled = not self.is_cbt_server
        self.vip_purchased = bool(saved.get("vip_claimed"))
        self.vip_claimed = bool(saved.get("vip_claimed"))
        self.vip_skipped_reason: str | None = (
            "VIP не входит в сценарий перевода"
            if self.goal == "money_transfer"
            else None
        )
        self.bc_exhausted = False
        self.bc_balance: int | None = None
        self._estimated_bc_balance: int | None = None

        self.dodge_won = False
        self.dodge_count = 0
        self.total_prizes_rolled = 0
        self.x10_opens = 0
        self.x1_opens = 0
        self._holiday_x10_exhausted = False
        self._holiday_spin_mode = "unknown"  # "unknown" | "type1_x1_fast" | "type1_x10"
        self._holiday_bc_resyncs = 0
        self._holiday_free_retries = 0
        self.reward_verified = False
        self.reward_items_total = 0
        self.reward_sample_names: list[str] = []
        self._holiday_reward_seq_start = 0

        # Detailed step-by-step diagnostic trace & failure pinpointing
        self._trace: deque[str] = deque(maxlen=320)
        self._trace_seq = 0
        self.failed_stage: str | None = None
        self.failed_stage_label: str | None = None
        self.failed_reason: str | None = None
        self.failed_at_utc: str | None = None
        self.last_sent: str | None = None
        self.last_received: str | None = None
        self._last_logged_wait: str | None = None

        self.known_level = int(saved.get("level") or 0) if mode == "existing" else 0
        self._initial_level: int | None = 1 if mode == "auto" else (self.known_level if self.known_level >= 1 else None)
        self._score_confirmed = False
        self._last_score_rpc_at = 0.0
        self._claim_triggered_exp = False
        self.cases_opened = 0
        self.exp_claimed_count = 0
        self.exp_claimed_points = 0
        self._pending_exp_points = 0
        self._exp_drops_unclaimed = 0
        self._spins_since_reward_check = 0
        self._claimed_reward_ids: set[int] = set()

        self._spawned_at: float | None = None
        self._was_registering = bool(mode == "auto")
        self._cinematic_until = 0.0
        self._tutorial_skip_done_at: float | None = None
        self._saw_prologue = False
        self._recovered_after_prologue = False
        self._tutorial_blocked_until = 0.0
        self._idle_reason: str | None = None
        self._donate_open_cycles = 0
        self._phase_started_at = 0.0
        self._next_action_at = 0.0
        self._retries = 0

        self._donate_open = False
        self._donate_closed_at = 0.0
        self._donate_cmd_replied = False
        self._donate_cmd_replies: list[str] = []
        self._info_dialog_open = False
        self._congratulate_open = False
        self._reward_open = False
        self._reward_seq = 0
        self._handled_reward_seq = -1
        self._rewards: list[dict] = []

        self._cases_open = False
        self._free_cases: dict[int, int] = {}
        self._case_unlock_idx = 0
        self._case_silent_probes = 0
        self._case_donate_reopens = 0
        self._case_reopen_attempts = 0
        self._last_case_unlock_sent: dict | None = None
        self._case_unlock_cached_payload_seen: dict | None = None
        self._unexpected_open_interface: int | None = None
        self._tried_direct_spin = False
        self._allow_direct_spin_once = False
        self._last_spin_type = 1
        self._last_spin_case_id = BUM_CASE_ID
        self._closed_cases_for_sweep = False
        self._pending_case_prizes: list[int] | None = None
        self._pending_news_hub_close = False
        self._pending_score_refresh = False

        if self.enabled:
            goal_desc = (
                "КЕЙС: СЕРДЦЕ ПРАЗДНИКА -> Dodge SRT Tomahawk"
                if self.goal == "holiday_dodge"
                else f"Кейс Бомжа -> ур.{self.target_level} -> счёт 1"
                if self.goal == "money_transfer"
                else f"VIP Silver 365д + ур.{self.target_level}"
            )
            self._record("INIT", f"аккаунт={self.nick} режим={self.mode} цель={goal_desc}")

    def _record(self, kind: str, message: str) -> None:
        if not self.is_cbt_server:
            return
        stamp = time.strftime("%H:%M:%S", time.gmtime())
        rel = time.monotonic() - self._created_mono
        line = f"[{stamp}] (+{rel:5.1f}s) [{self.state}] {kind}: {message}"
        if len(line) > 760:
            line = line[:759] + "…"
        with self._lock:
            if self._trace and self._trace[-1] == line:
                return
            self._trace.append(line)
            self._trace_seq += 1
        try:
            self._log(line)
        except Exception:
            pass

    def _mark_failure(self, stage: str, reason: str, *, overwrite: bool = True) -> None:
        clean_reason = _strip_color_tags(reason)[:280]
        with self._lock:
            if not overwrite and self.failed_stage is not None:
                return
            self.failed_stage = str(stage)
            self.failed_stage_label = stage_label(stage, self.goal)
            self.failed_reason = clean_reason
            self.failed_at_utc = time.strftime("%H:%M:%S UTC", time.gmtime())
        self._record("FAIL", f"Этап «{stage_label(stage, self.goal)}» ({stage}) — {clean_reason}")

    def _clear_failure(self) -> None:
        with self._lock:
            self.failed_stage = None
            self.failed_stage_label = None
            self.failed_reason = None
            self.failed_at_utc = None

    def trace_lines(self) -> list[str]:
        with self._lock:
            return list(self._trace)

    @property
    def trace_seq(self) -> int:
        return self._trace_seq

    def reset_on_disconnect(self) -> None:
        if not self.is_cbt_server:
            return
        prev_state = self.state
        if self.enabled and prev_state not in ("idle", "done", "partial", "disabled"):
            self._mark_failure(
                prev_state,
                f"потеряно соединение с сервером во время этапа «{stage_label(prev_state, self.goal)}»",
            )
            self._note(
                f"CBT2: соединение разорвано на этапе «{stage_label(prev_state, self.goal)}»"
            )
        elif self.enabled:
            self._record("DISCONNECT", f"соединение закрыто (состояние={prev_state})")
        self.world_settled = False
        if self.enabled and self.state not in ("done",):
            self.state = "idle"
        self._spawned_at = None
        self._cinematic_until = 0.0
        self._tutorial_skip_done_at = None
        self._saw_prologue = False
        self._recovered_after_prologue = False
        self._tutorial_blocked_until = 0.0
        self._idle_reason = None
        self._last_logged_wait = None
        self._donate_open_cycles = 0
        self._donate_open = False
        self._donate_closed_at = 0.0
        self._donate_cmd_replied = False
        self._info_dialog_open = False
        self._congratulate_open = False
        self._reward_open = False
        self._cases_open = False
        self._free_cases.clear()
        self._case_unlock_idx = 0
        self._case_silent_probes = 0
        self._case_donate_reopens = 0
        self._case_reopen_attempts = 0
        self._last_case_unlock_sent = None
        self._case_unlock_cached_payload_seen = None
        self._unexpected_open_interface = None
        self._tried_direct_spin = False
        self._allow_direct_spin_once = False
        self._closed_cases_for_sweep = False
        self._pending_case_prizes = None
        self._pending_news_hub_close = False
        self._retries = 0

    def on_registration_state(self, reg_state: str) -> None:
        if not self.is_cbt_server:
            return
        state_str = str(reg_state)
        if self.enabled:
            self._record("AUTH", f"состояние авторизации -> {state_str}")
        if state_str == "registering":
            # Brand-new character registration: clear any stale cached record for this nick.
            self._was_registering = True
            if self.enabled:
                self.vip_purchased = False
                self.vip_claimed = False
                self.known_level = 0
                self._initial_level = 1
                if self.goal != "holiday_dodge":
                    save_account_state(self.data_dir, self.ip, self.port, self.nick, None)
        elif state_str == "logging_in":
            self._was_registering = False

    def on_spawn(self) -> None:
        if not self.is_cbt_server:
            return
        if self._spawned_at is None:
            self._spawned_at = time.monotonic()
            if self.enabled:
                self._record("SPAWN", "отправлен RPC_SPAWN, ожидание готовности мира")

    def _exp_justified_max_level(self) -> int:
        """Maximum character level justified by claimed EXP on a fresh Level 1 character (8 EXP -> 2, 20 EXP -> 3)."""
        if not (self._was_registering or self._initial_level == 1):
            base = self._initial_level if (self._initial_level and self._initial_level >= 1) else 1
            if base == 2:
                return 3 if self.exp_claimed_points >= 12 else 2
            return max(base, 3)
        if self.exp_claimed_points >= EXP_FOR_LEVEL_3:
            return 3
        if self.exp_claimed_points >= EXP_FOR_LEVEL_2:
            return 2
        return 1

    def on_audio_stream(self, url: str) -> None:
        if not self.enabled or (self.state in ("done", "disabled") and self.world_settled):
            return
        if "lvlup" in str(url or "").casefold():
            now = time.monotonic()
            last_lvlup = getattr(self, "_last_lvlup_audio_at", 0.0)
            if now - last_lvlup >= 0.25:
                self._last_lvlup_audio_at = now
                base = self.known_level if self.known_level >= 1 else 1
                max_by_exp = self._exp_justified_max_level()
                candidate = min(base + 1, max_by_exp)
                if candidate > self.known_level:
                    self.known_level = candidate
                    self._score_confirmed = True
                    self._record("LEVEL", f"звук lvlUp.ogg -> уровень персонажа {self.known_level} (EXP={self.exp_claimed_points})")
                else:
                    self._record("INFO", f"звук lvlUp.ogg получен при EXP={self.exp_claimed_points} (ждём подтверждение score)")
            self._pending_score_refresh = True

    def on_text_message(self, text: str, *, source: str = "CHAT") -> None:
        if not self.is_cbt_server or not text:
            return
        if self.state in ("done", "disabled") and self.world_settled:
            return
        cleaned = _strip_color_tags(text)
        if not cleaned:
            return
        low = cleaned.casefold()
        if any(marker in low for marker in _TUTORIAL_BLOCK_MARKERS):
            self._tutorial_blocked_until = time.monotonic() + 3.0
            if self.enabled:
                self._record(f"{source}←", f"блокировка обучения: «{cleaned[:180]}»")
            if self.enabled and not self.vip_claimed and self.cases_opened == 0 and self.state not in ("done", "disabled"):
                self.state = "idle"
                if self.goal != "money_transfer":
                    self.vip_skipped_reason = None
                self._retries = 0
            return
        if not self.enabled:
            return

        is_player_noise = (source == "CHAT") and _is_player_chat_noise(cleaned)
        if is_player_noise:
            return
        if (
            any(marker in low for marker in _DIAGNOSTIC_CHAT_MARKERS)
            or (self.state not in ("idle", "done", "partial", "disabled") and ": " not in cleaned[:40])
        ):
            self._record(f"{source}←", f"«{cleaned[:220]}»")

        lvl = extract_level_from_text(cleaned)
        if lvl is not None and lvl > self.known_level:
            self.known_level = lvl
            self._score_confirmed = True
            self._pending_score_refresh = True
            self._record("LEVEL", f"по тексту сервера -> уровень {self.known_level}")

        if self.state not in ("idle", "done", "partial", "disabled"):
            if any(marker in low for marker in _INSUFFICIENT_BC_MARKERS):
                if self.state in ("vip_confirm_365", "vip_select_silver"):
                    self.vip_skipped_reason = f"недостаточно BC для VIP Silver 365д («{cleaned[:120]}»)"
                    self._mark_failure(self.state, self.vip_skipped_reason)
                elif self.state in ("case_open_spin", "case_collect", "case_unlock", "case_open_donate"):
                    self.bc_exhausted = True
                    self._record("WARN", f"сообщение о нехватке BC в {self.state}: «{cleaned[:140]}»")

    def on_receive_json(self, interface_id: int, data: dict) -> None:
        if not self.is_cbt_server or not isinstance(data, dict):
            return
        if self.state in ("done", "disabled") and self.world_settled and interface_id != INTERFACE_NEWS_HUB:
            return

        if interface_id == INTERFACE_CINEMATIC:
            ur = str(data.get("ur") or "")
            if data.get("o") == 1:
                self._cinematic_until = max(self._cinematic_until, time.monotonic() + 2.4)
                if ur.casefold().startswith("cin_ftue"):
                    self._saw_prologue = True
                if self.enabled:
                    self._record("UI←", f"id=76 Катсцена открыта ur={ur!r}")
            elif data.get("c") == 1:
                self._cinematic_until = min(self._cinematic_until, time.monotonic() + 0.8)
                if self.enabled:
                    self._record("UI←", "id=76 Катсцена закрыта (c=1)")
            return

        if interface_id in (INTERFACE_NOTIFICATION, INTERFACE_CALL_NOTIFICATION):
            parts = [str(data.get(k) or "").strip() for k in ("h", "i", "s") if data.get(k)]
            msg = " — ".join(p for p in parts if p)
            if msg:
                self.on_text_message(msg, source=f"NOTIFY({interface_id})")
            return

        if interface_id == INTERFACE_NEWS_HUB:
            if data.get("c") != 1:
                self._pending_news_hub_close = True
                if self.enabled:
                    self._record("UI←", f"id=116 NewsHub открыт {_compact_json(data, 120)} -> запланировано закрытие")
            return

        if not self.enabled:
            return

        if interface_id not in PASSIVE_HUD_INTERFACES:
            self.last_received = f"id={interface_id} {_compact_json(data, 240)}"

        if interface_id == INTERFACE_DONATE2:
            if isinstance(data.get("bc"), int) and not isinstance(data.get("bc"), bool):
                self.bc_balance = int(data["bc"])
                self._estimated_bc_balance = self.bc_balance
                min_case_bc = HOLIDAY_CASE_X1_BC if self.goal == "holiday_dodge" else BUM_CASE_COST_BC
                if self.goal == "holiday_dodge" and self._holiday_spin_mode == "type1_x10":
                    next_x10_cost = (
                        HOLIDAY_CASE_X10_DISCOUNT_BC if self.x10_opens == 0 else HOLIDAY_CASE_X10_FULL_BC
                    )
                    if self.bc_balance < next_x10_cost:
                        self._holiday_x10_exhausted = True
                if (
                    self.goal != "holiday_dodge"
                    and self.state in ("case_open_donate", "case_unlock", "case_open_spin")
                    and self.bc_balance < min_case_bc
                    and not self._has_free_case()
                ):
                    self.bc_exhausted = True
            if data.get("c") == 1 and data.get("o") != 1 and "action" not in data:
                self._donate_open = False
                self._donate_closed_at = time.monotonic()
                self._record("UI←", f"id=127 Donate2 закрыт {_compact_json(data, 160)}")
            else:
                self._donate_open = True
                self._donate_closed_at = 0.0
                self._case_silent_probes = 0
                if "cmd" in data and data.get("o") != 1:
                    self._donate_cmd_replied = True
                    reply_compact = _compact_json(data, 220)
                    if len(self._donate_cmd_replies) < 24:
                        self._donate_cmd_replies.append(reply_compact)
                    self._record("UI←", f"id=127 Donate2 ответ cmd {reply_compact}")
                else:
                    self._record("UI←", f"id=127 Donate2 открыт/обновлён {_compact_json(data, 640)}")
            return

        if interface_id == INTERFACE_INFO_DIALOG:
            if data.get("c") == 1 and data.get("o") != 1:
                self._info_dialog_open = False
                self._record("UI←", "id=108 InfoDialog закрыт")
            else:
                self._info_dialog_open = True
                self._case_silent_probes = 0
                self._record("UI←", f"id=108 InfoDialog открыт {_compact_json(data, 140)}")
            return

        if interface_id == INTERFACE_CONGRATULATE:
            if data.get("c") == 1 and data.get("o") != 1:
                self._congratulate_open = False
                self._record("UI←", "id=128 Congratulate закрыт")
            else:
                self._congratulate_open = True
                self.vip_purchased = True
                self._record("UI←", f"id=128 Congratulate открыт (покупка VIP подтверждена) {_compact_json(data, 140)}")
            return

        if interface_id == INTERFACE_REWARD:
            if data.get("c") == 1 and data.get("o") != 1 and "pr" not in data:
                self._reward_open = False
                self._record("UI←", "id=74 BpRewards закрыт")
                return
            if "pr" in data or data.get("o") == 1:
                self._reward_open = True
                if "pr" in data:
                    self._rewards = parse_reward_entries(data)
                    self._reward_seq += 1
                    preview = ", ".join(
                        f"{it['id']}:{it['name'] or '?'}" for it in self._rewards[:8]
                    )
                    if len(self._rewards) > 8:
                        preview += f" (+{len(self._rewards) - 8})"
                    self._record(
                        "UI←",
                        f"id=74 BpRewards список наград ({len(self._rewards)} шт.): [{preview}]",
                    )
                else:
                    self._record("UI←", f"id=74 BpRewards открыт без списка {_compact_json(data, 120)}")
            return

        if interface_id == INTERFACE_CASES:
            if data.get("c") == 1 and data.get("o") != 1 and "pr" not in data and "cc" not in data:
                self._cases_open = False
                self._record("UI←", f"id=73 Cases закрыт {_compact_json(data, 120)}")
                return
            self._cases_open = True
            self._donate_open = False
            self._case_silent_probes = 0
            if isinstance(data.get("cc"), list):
                for entry in data["cc"]:
                    if isinstance(entry, dict) and "id" in entry:
                        try:
                            cid = int(entry["id"])
                            cot = int(entry.get("cot") or 0)
                            self._free_cases[cid] = max(0, cot)
                        except (TypeError, ValueError):
                            pass
            if "pr" in data and data.get("t") in (2, None):
                raw_pr = data.get("pr")
                prizes = []
                if isinstance(raw_pr, list):
                    for item in raw_pr:
                        if isinstance(item, dict):
                            raw_id = item.get("id", item.get("awardId", item.get("i")))
                            if raw_id is not None and not isinstance(raw_id, bool):
                                try:
                                    prizes.append(int(raw_id))
                                except (TypeError, ValueError):
                                    pass
                        elif not isinstance(item, bool):
                            try:
                                prizes.append(int(item))
                            except (TypeError, ValueError):
                                pass
                elif isinstance(raw_pr, dict):
                    raw_id = raw_pr.get("id", raw_pr.get("awardId", raw_pr.get("i")))
                    if raw_id is not None and not isinstance(raw_id, bool):
                        try:
                            prizes.append(int(raw_id))
                        except (TypeError, ValueError):
                            pass
                elif not isinstance(raw_pr, bool):
                    try:
                        prizes.append(int(raw_pr))
                    except (TypeError, ValueError):
                        pass
                self._pending_case_prizes = prizes
                self._record("UI←", f"id=73 Cases результат прокрутки pr={prizes} raw={_compact_json(data, 140)}")
            else:
                free_info = {k: v for k, v in self._free_cases.items() if v > 0}
                self._record(
                    "UI←",
                    f"id=73 Cases меню открыто/обновлено (бесплатные={free_info}) {_compact_json(data, 140)}",
                )
            return

        if interface_id not in PASSIVE_HUD_INTERFACES and self.state not in ("idle", "done", "partial", "disabled"):
            self._record("UI←", f"id={interface_id} сторонний интерфейс {_compact_json(data, 160)}")
            # First-time Cases onboarding can be delivered as a separate JSON window just
            # after interface 73. Queue it for dismissal without throwing away the Cases menu.
            if (
                self.state in ("case_unlock", "case_open_spin", "case_collect")
                and self._cases_open
                and data.get("c") != 1
            ):
                self._unexpected_open_interface = int(interface_id)
                self._case_silent_probes = 0
            elif self.state == "case_unlock" and data.get("c") != 1:
                self._unexpected_open_interface = int(interface_id)
                self._donate_open = False
                self._case_silent_probes = 0

    def is_active(self) -> bool:
        """True while the state machine is waiting post-spawn or driving packets (0.2s tick)."""
        if not self.is_cbt_server:
            return False
        if not self.enabled:
            return not self.world_settled
        if self.state in ("done", "partial", "disabled"):
            return False
        return not self.world_settled or self.state != "idle"

    def is_ready_for_autotext(self) -> bool:
        """Autotext on CBT2 is allowed only after station spawn (and auto-setup when enabled)."""
        if not self.is_cbt_server:
            return True
        if not self.enabled:
            return bool(self.world_settled)
        if self.state == "done":
            return True
        if self.state == "partial":
            if self._saw_prologue and self._tutorial_skip_done_at is None and not self._recovered_after_prologue:
                return False
            return True
        return False

    def _enter(self, new_state: str, *, delay: float = 0.0, detail: str = "") -> None:
        now = time.monotonic()
        prev = self.state
        self.state = new_state
        self._phase_started_at = now
        self._next_action_at = now + delay
        self._retries = 0
        if prev != new_state:
            extra = f" ({detail})" if detail else ""
            self._record("STAGE", f"{prev} -> {new_state}: {stage_label(new_state, self.goal)}{extra}")

    def _refresh_score(self, api, *, force_rpc: bool = False) -> int:
        try:
            now = time.monotonic()
            players = api.session.players
            bot_id = int(getattr(players.bot, "player_id", -1))
            if force_rpc and now - self._last_score_rpc_at >= 1.1:
                self._last_score_rpc_at = now
                api.sendscoresandpings()
                score = int(players.get_bot_score())
            else:
                score = int(api.getbotscore())
            if bot_id in getattr(players, "_scores_pings", {}) or score > 0:
                self._score_confirmed = True
                if self._initial_level is None and score >= 1:
                    self._initial_level = score
                prev_lvl = self.known_level
                if score > self.known_level:
                    self.known_level = score
                elif score >= 1 and self.known_level == 0:
                    self.known_level = score
                if self.known_level != prev_lvl:
                    self._record("LEVEL", f"таблица игроков (score) -> уровень {self.known_level}")
        except Exception:
            pass
        return self.known_level

    def _effective_level(self) -> int:
        return self.known_level if self.known_level >= 1 else 1

    def _remaining_exp_for_target(self) -> int:
        """Exact remaining EXP points required to reach `target_level` (20 EXP total for Level 1 -> 3)."""
        if self.known_level >= self.target_level:
            return 0
        if self.target_level == 3:
            if self._was_registering or self._initial_level in (None, 0, 1):
                if self.known_level == 2 and self.exp_claimed_points < EXP_FOR_LEVEL_2:
                    return max(0, 12 - self.exp_claimed_points)
                return max(0, EXP_FOR_LEVEL_3 - self.exp_claimed_points)
            if self._initial_level == 2:
                return max(0, 12 - self.exp_claimed_points)
        return max(0, (self.target_level - self._effective_level()) * 12 - self.exp_claimed_points)

    def _persist(self) -> None:
        if not self.enabled or self.goal == "holiday_dodge":
            return
        if self.vip_claimed or self.known_level >= self.target_level:
            save_account_state(
                self.data_dir,
                self.ip,
                self.port,
                self.nick,
                {
                    "vip_claimed": bool(self.vip_claimed),
                    "level": int(max(self.known_level, 1)),
                    "updated_at": int(time.time()),
                },
            )

    def _pick_vip_reward(self, *, allow_unnumbered: bool) -> dict | None:
        for item in self._rewards:
            if item["id"] not in self._claimed_reward_ids and is_target_vip_reward(
                item["name"], item["raw"], allow_unnumbered_silver=False
            ):
                return item
        if allow_unnumbered:
            for item in self._rewards:
                if item["id"] not in self._claimed_reward_ids and is_target_vip_reward(
                    item["name"], item["raw"], allow_unnumbered_silver=True
                ):
                    return item
        return None

    def _pick_exp_reward(self) -> dict | None:
        for item in self._rewards:
            if item["id"] not in self._claimed_reward_ids and is_exp_reward(item["name"], item["raw"]):
                return item
        return None

    def _send_chat(self, api, command: str, *, note: str = "") -> None:
        extra = f" ({note})" if note else ""
        self.last_sent = f"CHAT {command}"
        self._record("CHAT→", f"{command}{extra}")
        api.sendchat(command)

    def _send_json(self, api, interface_id: int, data: dict, packet_name: str = "interface_cbt2") -> bool:
        """Send interface JSON with `PacketReliability.RELIABLE` (not `RELIABLE_ORDERED`)."""
        session = getattr(api, "session", None)
        if session is not None and hasattr(session, "send_json"):
            ok = bool(session.send_json(interface_id, data, packet_name=packet_name))
        else:
            ok = bool(api.send_json(interface_id, data))
        compact = _compact_json(data, 160)
        self.last_sent = f"id={interface_id} {compact}"
        self._record("UI→", f"id={interface_id} ({packet_name}) {compact} -> sent={ok}")
        return ok

    def _claim_reward_item(self, api, item: dict, kind: str) -> bool:
        reward_id = int(item["id"])
        sent = self._send_json(api, INTERFACE_REWARD, {"t": 4, "id": reward_id, "s": 1}, "interface_reward_take")
        if sent:
            self._claimed_reward_ids.add(reward_id)
            if kind == "vip":
                self.vip_claimed = True
                self.vip_purchased = True
                self._persist()
                msg = f"CBT2: активирована награда «{item['name']}» (ID {reward_id})"
                self._record("OK", msg)
                self._note(msg)
            else:
                pts = parse_exp_amount(item["name"], item["raw"])
                self.exp_claimed_count += 1
                self.exp_claimed_points += pts
                self._pending_exp_points = max(0, self._pending_exp_points - (pts or 8))
                self._exp_drops_unclaimed = max(0, self._exp_drops_unclaimed - 1)
                self._pending_score_refresh = True
                msg = f"CBT2: забран опыт «{item['name']}» (ID {reward_id}, +{pts} EXP)"
                self._record("OK", msg)
                self._note(f"CBT2: забран опыт «{item['name']}» (ID {reward_id})")
        return sent

    def _has_free_case(self) -> bool:
        if self.goal == "holiday_dodge":
            return self._free_cases.get(HOLIDAY_HEART_CASE_ID, 0) > 0
        return any(cot > 0 for cot in self._free_cases.values())

    def _can_open_more_cases(self) -> bool:
        if self.cases_opened >= self.max_cases:
            return False
        return (not self.bc_exhausted) or self._has_free_case()

    def _pick_spin_case_id(self) -> int | None:
        if self.cases_opened >= self.max_cases:
            return None
        if self.goal == "holiday_dodge":
            # Keep asking the server to open until it explicitly rejects the spin;
            # the local BC estimate can lag milestone-case/free-case updates.
            if not self.bc_exhausted or self._free_cases.get(HOLIDAY_HEART_CASE_ID, 0) > 0:
                return HOLIDAY_HEART_CASE_ID
            return None
        if not self.bc_exhausted:
            return BUM_CASE_ID
        if self._free_cases.get(BUM_CASE_ID, 0) > 0:
            return BUM_CASE_ID
        for cid, cot in self._free_cases.items():
            if cot > 0:
                return cid
        return None

    @staticmethod
    def _ordered_case_unlock_candidates() -> list[dict]:
        cached = _get_cached_case_unlock_payload()
        ordered: list[dict] = []
        if cached is not None:
            ordered.append(dict(cached))
        for item in DONATE2_OPEN_CASES_CANDIDATES:
            if item not in ordered:
                ordered.append(dict(item))
        return ordered

    def _close_unexpected_interface(self, api, uid: int) -> None:
        self._send_json(api, uid, dict(CLOSE_JSON))
        if uid == INTERFACE_DONATE_LEGACY:
            self._send_json(api, uid, {"t": 3})
        elif uid == INTERFACE_NEWS_HUB:
            self._send_json(api, uid, dict(NEWS_HUB_CLOSE))

    def _close_open_menus(self, api) -> None:
        if self._unexpected_open_interface is not None:
            uid = self._unexpected_open_interface
            self._unexpected_open_interface = None
            self._close_unexpected_interface(api, uid)
        if self._cases_open:
            self._send_json(api, INTERFACE_CASES, dict(CASE_MENU_CLOSE), "interface_case_menu_close")
            self._cases_open = False
            self._send_json(api, INTERFACE_DONATE2, dict(CLOSE_JSON))
            self._donate_open = False
        if self._info_dialog_open:
            self._send_json(api, INTERFACE_INFO_DIALOG, dict(INFO_DIALOG_CANCEL_VIP_365))
            self._info_dialog_open = False
        if self._congratulate_open:
            self._send_json(api, INTERFACE_CONGRATULATE, dict(CLOSE_JSON))
            self._congratulate_open = False
        if self._donate_open:
            self._send_json(api, INTERFACE_DONATE2, dict(CLOSE_JSON))
            self._donate_open = False
        if self._reward_open:
            self._send_json(api, INTERFACE_REWARD, dict(CLOSE_JSON), "interface_close_reward")
            self._reward_open = False

    def _finish(self, api, *, fail_stage: str | None = None, fail_reason: str | None = None) -> None:
        finishing_from = fail_stage or self.state
        self._close_open_menus(api)
        if self.goal == "holiday_dodge":
            if fail_reason is None and self.cases_opened > 0:
                self._clear_failure()
                self.state = "done"
                self.world_settled = True
                dodge_note = f", выбито Dodge SRT Tomahawk: {self.dodge_count}" if self.dodge_count else ""
                reward_note = f", в /reward проверено: {self.reward_items_total}" if self.reward_verified else ""
                msg = (
                    f"CBT2: «КЕЙС: СЕРДЦЕ ПРАЗДНИКА» завершён "
                    f"(открытий: {self.cases_opened}, призов: {self.total_prizes_rolled}{reward_note}{dodge_note})"
                )
                self._record("DONE", msg)
                self._note(msg)
                self._rewards.clear()
                self._donate_cmd_replies.clear()
                self._free_cases.clear()
                if not self.keep_full_trace:
                    with self._lock:
                        if len(self._trace) > 36:
                            items = list(self._trace)
                            self._trace = deque(items[:6] + items[-24:], maxlen=32)
            else:
                if fail_reason:
                    self._mark_failure(finishing_from, fail_reason)
                elif self.failed_stage is None:
                    self._mark_failure(
                        finishing_from,
                        f"остановлено на этапе «{stage_label(finishing_from, self.goal)}» (открыто кейсов: {self.cases_opened})",
                    )
                self.state = "partial"
                self._record("PARTIAL", self.summary())
                self._note("CBT2: открытие праздничного кейса завершено частично — " + self.summary())
            return
        self._refresh_score(api, force_rpc=True)
        self._persist()
        if self.known_level >= self.target_level and (
            self.vip_claimed or self.goal == "money_transfer"
        ):
            self._clear_failure()
            self.state = "done"
            self.world_settled = True
            msg = (
                f"CBT2: уровень {self.known_level} достигнут для денежного перевода"
                if self.goal == "money_transfer"
                else f"CBT2: автопрокачка завершена — VIP Silver 365д активирован, уровень {self.known_level}"
            )
            self._record("DONE", msg)
            self._note(msg)
            self._rewards.clear()
            self._donate_cmd_replies.clear()
            self._free_cases.clear()
            if not self.keep_full_trace:
                with self._lock:
                    if len(self._trace) > 36:
                        items = list(self._trace)
                        self._trace = deque(items[:6] + items[-24:], maxlen=32)
        else:
            if fail_reason:
                self._mark_failure(finishing_from, fail_reason)
            elif self.failed_stage is None:
                if (
                    self.goal != "money_transfer"
                    and not self.vip_claimed
                    and self.vip_skipped_reason
                ):
                    self._mark_failure("vip_confirm_365", self.vip_skipped_reason)
                elif self.bc_exhausted and self.known_level < self.target_level:
                    self._mark_failure(
                        finishing_from,
                        f"закончились BC до достижения {self.target_level} ур. (текущий ур. {self._effective_level()}, кейсов: {self.cases_opened})",
                    )
                elif self.cases_opened >= self.max_cases and self.known_level < self.target_level:
                    self._mark_failure(
                        finishing_from,
                        f"достигнут лимит {self.max_cases} кейсов, уровень {self._effective_level()}/{self.target_level}",
                    )
                else:
                    self._mark_failure(
                        finishing_from,
                        f"остановлено на этапе «{stage_label(finishing_from, self.goal)}» (VIP={self.vip_claimed}, ур.={self._effective_level()}/{self.target_level}, кейсов={self.cases_opened})",
                    )
            self.state = "partial"
            self._record("PARTIAL", self.summary())
            self._note("CBT2: автопрокачка завершена частично — " + self.summary())

    def _prologue_block_reason(
        self,
        now: float,
        *,
        tutorial_mode: bool,
        tutorial_seen: bool,
        tutorial_quest_active: bool,
        tutorial_task,
        tutorial_confirmation_sent: bool,
        tutorial_skip_busy: bool,
    ) -> str | None:
        if tutorial_seen or tutorial_quest_active:
            self._saw_prologue = True
        if now < self._cinematic_until:
            return "ожидание завершения катсцены (76)…"
        if now < self._tutorial_blocked_until:
            return "ожидание снятия блокировки обучения…"
        if tutorial_mode and (tutorial_quest_active or tutorial_task is not None):
            return "ожидание завершения обучения…"
        if not tutorial_mode and self._saw_prologue:
            if not tutorial_confirmation_sent:
                if self._spawned_at is None or now - self._spawned_at < 45.0:
                    return "ожидание пропуска обучения Дяди Славы (/stopq)…"
            else:
                if self._tutorial_skip_done_at is None:
                    self._tutorial_skip_done_at = now if not tutorial_quest_active else (now + 0.7)
                if tutorial_quest_active and now < self._tutorial_skip_done_at + 2.0:
                    return "ожидание закрытия задания Дяди Славы…"
                if now - self._tutorial_skip_done_at < 2.0:
                    return "ожидание спавна на вокзале после /stopq…"
        if tutorial_skip_busy and (self._spawned_at is None or now - self._spawned_at < 8.0):
            return "ожидание пропуска обучения (/stopq)…"
        if self._was_registering and not tutorial_mode and not self._saw_prologue:
            if self._spawned_at is not None and now - self._spawned_at < 2.8:
                return "ожидание инициализации мира после регистрации…"
        return None

    def tick(self, api, *, auth_state: str, spawn_queued: bool, spawn_options,
             server_position, tutorial_mode: bool = False,
             tutorial_seen: bool = False, tutorial_quest_active: bool = False,
             tutorial_task=None, tutorial_confirmation_sent: bool = False,
             tutorial_skip_busy: bool = False,
             manual_busy: bool = False) -> None:
        if not self.is_cbt_server:
            return
        if auth_state not in ("authenticated", "submitted") or not api.is_connected():
            return

        if tutorial_seen or tutorial_quest_active:
            self._saw_prologue = True
        now = time.monotonic()
        if tutorial_confirmation_sent and self._tutorial_skip_done_at is None:
            self._tutorial_skip_done_at = now if not tutorial_quest_active else (now + 0.7)
            if self.enabled:
                self._record("STOPQ", "подтверждение пропуска обучения Дяди Славы (/stopq) отправлено")

        if self._pending_news_hub_close:
            self._pending_news_hub_close = False
            try:
                self._send_json(api, INTERFACE_NEWS_HUB, dict(NEWS_HUB_CLOSE))
            except Exception:
                pass

        # When "Автопрокачка" is turned OFF in Settings, still track station-spawn readiness
        # after Uncle Slava `/stopq` without opening `/donate` or `/reward`.
        if not self.enabled:
            if self.world_settled:
                return
            in_world = bool(
                spawn_queued
                and spawn_options is None
                and (server_position is not None or api.getbotsyncstate() == "onfoot")
            )
            if not in_world:
                return
            if self._spawned_at is None:
                self._spawned_at = now
            block_reason = self._prologue_block_reason(
                now,
                tutorial_mode=tutorial_mode,
                tutorial_seen=tutorial_seen,
                tutorial_quest_active=tutorial_quest_active,
                tutorial_task=tutorial_task,
                tutorial_confirmation_sent=tutorial_confirmation_sent,
                tutorial_skip_busy=tutorial_skip_busy,
            )
            if block_reason is None and now - self._spawned_at >= 0.9:
                self.world_settled = True
            return

        if self.state in ("done", "disabled"):
            return

        if (
            self.state == "partial"
            and not self._recovered_after_prologue
            and self._saw_prologue
            and tutorial_confirmation_sent
            and not self.vip_purchased
            and self.cases_opened == 0
        ):
            self._recovered_after_prologue = True
            self._clear_failure()
            if self.goal != "money_transfer":
                self.vip_skipped_reason = None
            self.bc_exhausted = False
            self._donate_open_cycles = 0
            self.state = "idle"
            self.world_settled = False
            self._record("RECOVER", "обучение Дяди Славы пропущено (/stopq) -> перезапуск автопрокачки")
            self._note("CBT2: обучение Дяди Славы пропущено (/stopq) — запускаем автопрокачку")
        if self.state == "partial":
            return

        if manual_busy:
            return

        if self._pending_score_refresh:
            self._pending_score_refresh = False
            self._refresh_score(api, force_rpc=True)
        else:
            self._refresh_score(api, force_rpc=False)

        block_reason = self._prologue_block_reason(
            now,
            tutorial_mode=tutorial_mode,
            tutorial_seen=tutorial_seen,
            tutorial_quest_active=tutorial_quest_active,
            tutorial_task=tutorial_task,
            tutorial_confirmation_sent=tutorial_confirmation_sent,
            tutorial_skip_busy=tutorial_skip_busy,
        )

        # If Uncle Slava's prologue or intro cutscene interrupted an early attempt before any BC was spent,
        # pause back into `idle` so `/donate` & `/reward` run cleanly after cutscenes and `/stopq` finish.
        if (
            self.state != "idle"
            and block_reason is not None
            and not self._recovered_after_prologue
            and not self.vip_purchased
            and self.cases_opened == 0
        ):
            self._recovered_after_prologue = True
            self._clear_failure()
            if self.goal != "money_transfer":
                self.vip_skipped_reason = None
            self.bc_exhausted = False
            self._donate_open_cycles = 0
            self.state = "idle"
            self.world_settled = False
            self._idle_reason = block_reason
            self._record("PAUSE", f"возврат в ожидание из-за пролога/катсцены: {block_reason}")
            self._note(f"CBT2: пауза автопрокачки ({block_reason})")
            return

        # Wait for character spawn and Uncle Slava `/stopq` settle before starting.
        if self.state == "idle":
            in_world = bool(
                spawn_queued
                and spawn_options is None
                and (server_position is not None or api.getbotsyncstate() == "onfoot")
            )
            if not in_world:
                self._idle_reason = "ожидание спавна персонажа…"
                if self._last_logged_wait != self._idle_reason:
                    self._last_logged_wait = self._idle_reason
                    self._record("WAIT", self._idle_reason)
                return
            if self._spawned_at is None:
                self._spawned_at = now
                block_reason = self._prologue_block_reason(
                    now,
                    tutorial_mode=tutorial_mode,
                    tutorial_seen=tutorial_seen,
                    tutorial_quest_active=tutorial_quest_active,
                    tutorial_task=tutorial_task,
                    tutorial_confirmation_sent=tutorial_confirmation_sent,
                    tutorial_skip_busy=tutorial_skip_busy,
                )
            if block_reason is not None:
                self._idle_reason = block_reason
                if self._last_logged_wait != block_reason:
                    self._last_logged_wait = block_reason
                    self._record("WAIT", block_reason)
                return
            if now - self._spawned_at < 0.9:
                self._idle_reason = "подготовка после спавна…"
                return
            self.world_settled = True
            self._idle_reason = ""
            self._last_logged_wait = None
            if self.goal == "holiday_dodge":
                self._enter_cases_flow(api, delay=0.1, reset_candidates=True)
                return
            self._refresh_score(api, force_rpc=True)
            self._enter("wait_score", detail=f"начальный уровень={self.known_level or '?'}")
            return

        # Wake up immediately when an awaited server interface packet arrives mid-backoff.
        donate_close_settled = (
            not self._donate_open
            and self._donate_closed_at > 0
            and (now - self._donate_closed_at) >= 0.65
        )
        awaited_arrived = (
            (self.state == "case_open_donate" and self._retries > 0 and (self._donate_open or self._cases_open))
            or (
                self.state == "case_unlock"
                and self._case_unlock_idx > 0
                and (
                    self._cases_open
                    or self._pending_case_prizes is not None
                    or self._unexpected_open_interface is not None
                    or self._donate_cmd_replied
                    or donate_close_settled
                )
            )
            or (
                self.state == "case_open_spin"
                and self._retries > 0
                and (self._pending_case_prizes is not None or self.bc_exhausted)
            )
            or (
                self.state == "holiday_reward_prepare"
                and self._closed_cases_for_sweep
                and self._donate_open
            )
            or (
                self.state in ("initial_reward_open", "reward_sweep_open", "holiday_reward_open")
                and self._retries > 0
                and self._reward_open
                and self._handled_reward_seq != self._reward_seq
            )
        )
        if now < self._next_action_at and not awaited_arrived:
            return

        if self.state == "wait_score":
            if not self._score_confirmed and now - self._phase_started_at < 1.2:
                self._refresh_score(api, force_rpc=(now - self._phase_started_at >= 0.6))
                self._next_action_at = now + 0.2
                return
            if self.known_level >= self.target_level and (
                self.vip_claimed or self.goal == "money_transfer"
            ):
                self._clear_failure()
                self.state = "done"
                msg = (
                    f"CBT2: уровень {self.known_level} готов для денежного перевода"
                    if self.goal == "money_transfer"
                    else f"CBT2: VIP Silver 365д уже активен, уровень {self.known_level} (>= {self.target_level})"
                )
                self._record("DONE", msg)
                self._note(msg)
                return
            self._enter("initial_reward_open", detail=f"уровень={self.known_level or 1}")

        if self.state == "initial_reward_open":
            if self._reward_open and self._handled_reward_seq != self._reward_seq:
                self._enter("initial_reward_claim")
            elif self._retries == 0:
                self._handled_reward_seq = self._reward_seq
                self._send_chat(api, "/reward", note="начальная проверка наград")
                self._retries = 1
                self._next_action_at = now + 0.25
                return
            elif now - self._phase_started_at >= 2.2:
                self._record("INFO", "начальный /reward не прислал окно 74 за 2.2с (список пуст) -> идём дальше")
                self._next_step_after_reward_sweep(api)
                return
            else:
                return

        if self.state == "initial_reward_claim":
            self._step_claim_rewards(api, allow_unnumbered_vip=False)
            return

        if self.state == "vip_open_donate":
            if self._donate_open:
                self._enter("vip_select_silver", delay=0.15)
                return
            elapsed = now - self._phase_started_at
            if self._retries < 4 and elapsed >= self._retries * 2.2:
                self._close_open_menus(api)
                self._send_chat(api, "/donate", note=f"попытка #{self._retries + 1} для VIP")
                self._retries += 1
                if self._retries == 1:
                    self._note("CBT2: открываем /donate для покупки VIP Silver на 365 дней")
                self._next_action_at = now + 0.3
                return
            if elapsed >= 9.2:
                if self._donate_open_cycles < 1:
                    self._donate_open_cycles += 1
                    self._record("WARN", "тайм-аут открытия /donate (127) -> повторный цикл через 2.5с")
                    self._enter("vip_open_donate", delay=2.5)
                    return
                self.vip_skipped_reason = "не открылся интерфейс /donate (127) за 2 цикла"
                self._mark_failure("vip_open_donate", self.vip_skipped_reason)
                self._note("CBT2: " + self.vip_skipped_reason)
                self._next_step_after_vip(api)
            return

        if self.state == "vip_select_silver":
            if self._info_dialog_open:
                self._enter("vip_confirm_365", delay=0.15)
                return
            if self._retries == 0 or (self._retries == 1 and now - self._phase_started_at >= 1.5):
                self._send_json(api, INTERFACE_DONATE2, dict(DONATE2_SELECT_VIP_SILVER))
                self._retries += 1
                self._next_action_at = now + 0.25
                return
            if now - self._phase_started_at >= 3.0:
                self._record("WARN", "окно 108 InfoDialog не пришло явно за 3.0с -> пробуем прямое подтверждение VIP 365д")
                self._enter("vip_confirm_365")
            return

        if self.state == "vip_confirm_365":
            if self._congratulate_open:
                self._enter("vip_to_rewards", delay=0.15)
                return
            if self.vip_skipped_reason is not None:
                self._mark_failure("vip_confirm_365", self.vip_skipped_reason, overwrite=False)
                self._note("CBT2: " + self.vip_skipped_reason)
                self._close_open_menus(api)
                self._next_step_after_vip(api, delay=0.45)
                return
            if self._retries == 0:
                self._send_json(api, INTERFACE_INFO_DIALOG, dict(INFO_DIALOG_CONFIRM_VIP_365))
                self._retries = 1
                self._note("CBT2: подтверждена покупка VIP Silver на 365 дней (3 099 BC)")
                self._next_action_at = now + 0.3
                return
            if now - self._phase_started_at >= 3.2:
                self._record("WARN", "окно 128 Congratulate не пришло за 3.2с -> проверяем /reward напрямую")
                self._close_open_menus(api)
                self._handled_reward_seq = self._reward_seq
                self._send_chat(api, "/reward", note="проверка покупки VIP")
                self._enter("vip_wait_rewards_fallback", delay=0.25)
            return

        if self.state == "vip_to_rewards":
            if self._reward_open and self._handled_reward_seq != self._reward_seq:
                self._enter("vip_claim_reward")
                return
            if self._retries == 0:
                self._handled_reward_seq = self._reward_seq
                self._congratulate_open = False
                self._donate_open = False
                self._send_json(api, INTERFACE_CONGRATULATE, dict(CONGRATULATE_TO_REWARDS))
                self._retries = 1
                self._next_action_at = now + 0.25
                return
            if self._retries == 1 and now - self._phase_started_at >= 1.6:
                self._send_json(api, INTERFACE_DONATE2, dict(CLOSE_JSON))
                self._send_chat(api, "/reward", note="резервное открытие наград после 128")
                self._retries = 2
                self._next_action_at = now + 0.25
                return
            if now - self._phase_started_at >= 3.4:
                self.vip_skipped_reason = "не удалось открыть /reward (74) после покупки VIP"
                self._mark_failure("vip_to_rewards", self.vip_skipped_reason)
                self._next_step_after_vip(api)
            return

        if self.state == "vip_wait_rewards_fallback":
            if self._reward_open and self._handled_reward_seq != self._reward_seq:
                if self._pick_vip_reward(allow_unnumbered=True) is not None:
                    self.vip_purchased = True
                    self._enter("vip_claim_reward")
                else:
                    self.vip_skipped_reason = "покупка VIP Silver 365д не появилась в /reward (74)"
                    self._mark_failure("vip_wait_rewards_fallback", self.vip_skipped_reason)
                    self._note("CBT2: " + self.vip_skipped_reason)
                    self._step_claim_rewards(api, allow_unnumbered_vip=False)
                return
            if now - self._phase_started_at >= 2.4:
                self.vip_skipped_reason = "сервер не открыл /reward (74) и не подтвердил VIP Silver 365д"
                self._mark_failure("vip_wait_rewards_fallback", self.vip_skipped_reason)
                self._note("CBT2: " + self.vip_skipped_reason)
                self._next_step_after_vip(api)
            return

        if self.state == "vip_claim_reward":
            self._step_claim_rewards(api, allow_unnumbered_vip=True)
            return

        if self.state == "case_open_donate":
            if self.goal != "holiday_dodge" and self.known_level >= self.target_level:
                self._finish(api)
                return
            if not self._can_open_more_cases():
                if self.goal == "holiday_dodge":
                    if self.cases_opened > 0 and not self.reward_verified:
                        self._enter("holiday_reward_prepare", delay=0.2)
                    else:
                        self._finish(
                            api,
                            fail_stage=None if self.cases_opened > 0 else "case_open_donate",
                            fail_reason=(
                                None
                                if self.cases_opened > 0
                                else "недостаточно BC для открытия «КЕЙС: СЕРДЦЕ ПРАЗДНИКА»"
                            ),
                        )
                elif self._spins_since_reward_check > 0:
                    self._enter_reward_sweep(api)
                else:
                    self._finish(
                        api,
                        fail_stage="case_open_donate",
                        fail_reason=(
                            "недостаточно BC и нет бесплатных кейсов для прокачки до 3 ур."
                            if self.bc_exhausted
                            else f"достигнут лимит {self.max_cases} кейсов"
                        ),
                    )
                return
            if self._pending_case_prizes is not None:
                self._enter("case_collect")
                return
            if self._cases_open:
                if self._last_case_unlock_sent is not None and _get_cached_case_unlock_payload() is None:
                    _set_cached_case_unlock_payload(self._last_case_unlock_sent, self.data_dir)
                    self._record("OK", f"найдена рабочая команда Donate2->Cases: {_compact_json(self._last_case_unlock_sent)}")
                self._enter("case_open_spin", delay=0.2)
                return
            if self._donate_open:
                self._enter("case_unlock", delay=0.25)
                return
            elapsed = now - self._phase_started_at
            if self._retries < 3 and elapsed >= self._retries * 2.0:
                self._close_open_menus(api)
                self._send_chat(api, "/donate", note=f"для перехода в «Кейсы», попытка #{self._retries + 1}")
                self._retries += 1
                if self._retries == 1 and self._case_donate_reopens == 0:
                    if self.goal == "holiday_dodge":
                        self._note("CBT2: открываем /donate -> «Кейсы» («КЕЙС: СЕРДЦЕ ПРАЗДНИКА»)")
                    else:
                        self._note("CBT2: открываем /donate -> «Кейсы» для прокачки до 3 уровня")
                self._next_action_at = now + 0.35
                return
            if elapsed >= 6.4:
                self._record("WARN", "тайм-аут открытия /donate (127) перед кейсами -> пробуем прямой запрос 73")
                if not self._tried_direct_spin:
                    self._tried_direct_spin = True
                    self._allow_direct_spin_once = True
                    self._enter("case_open_spin", delay=0.25)
                elif self.goal != "holiday_dodge" and self._spins_since_reward_check > 0:
                    self._enter_reward_sweep(api)
                else:
                    self._finish(
                        api,
                        fail_stage="case_open_donate",
                        fail_reason="сервер не открыл /donate (127) перед разделом «Кейсы»",
                    )
            return

        if self.state == "case_unlock":
            # First entry to Cases can trigger a one-time tutorial window alongside interface 73.
            # Dismiss that overlay before treating the Cases menu as ready.
            if self._info_dialog_open:
                self._record("INFO", "закрываем обучающее/побочное окно InfoDialog (108) перед открытием кейсов")
                self._send_json(api, INTERFACE_INFO_DIALOG, dict(INFO_DIALOG_CANCEL_VIP_365))
                self._send_json(api, INTERFACE_INFO_DIALOG, dict(CLOSE_JSON))
                self._info_dialog_open = False
                self._next_action_at = now + 0.3
                return
            if self._unexpected_open_interface is not None:
                uid = self._unexpected_open_interface
                self._unexpected_open_interface = None
                self._close_unexpected_interface(api, uid)
                if self._cases_open:
                    self._record("INFO", f"закрыто обучающее окно id={uid}; продолжаем с уже открытым меню кейсов")
                    self._next_action_at = now + 0.35
                elif not self._donate_open and self._case_donate_reopens < 20:
                    self._record("INFO", f"закрываем стороннее окно id={uid} и повторно открываем /donate")
                    self._case_donate_reopens += 1
                    self._enter("case_open_donate", delay=0.4, detail=f"переоткрытие после id={uid}")
                else:
                    self._next_action_at = now + 0.35
                return
            if self._pending_case_prizes is not None:
                self._enter("case_collect")
                return
            if self._cases_open:
                if self._last_case_unlock_sent is not None:
                    _set_cached_case_unlock_payload(self._last_case_unlock_sent, self.data_dir)
                    self._record("OK", f"найдена рабочая команда Donate2->Cases: {_compact_json(self._last_case_unlock_sent)}")
                self._note("CBT2: открыто меню «Кейсы» (73)")
                self._enter("case_open_spin", delay=0.25)
                return
            # In live CBT2 (`cbt2_donate.txt:2809->2816, 3644->3650`), server sends `127 {"c":1}`
            # ~25–150ms BEFORE `73 {"t":1,"cc":[...]}`. Allow 0.65s settle window for `73` to arrive.
            if (
                not self._donate_open
                and self._donate_closed_at > 0
                and (now - self._donate_closed_at) < 0.65
            ):
                self._next_action_at = self._donate_closed_at + 0.65
                return
            # The five New Dodge workers run in separate processes. If one worker discovers
            # the working 127->73 command, the others may already be probing with an empty
            # startup cache. Reload the shared cache during probing and try new discoveries
            # immediately instead of making every account traverse all 87 variants.
            _load_disk_protocol_cache(self.data_dir)
            cached_payload = _get_cached_case_unlock_payload()
            if (
                cached_payload is not None
                and cached_payload != self._case_unlock_cached_payload_seen
                and self._donate_open
            ):
                candidates = self._ordered_case_unlock_candidates()
                if self._case_unlock_idx == 0 and candidates and candidates[0] == cached_payload:
                    self._case_unlock_idx = 1
                self._case_unlock_cached_payload_seen = dict(cached_payload)
                self._case_silent_probes += 1
                self._donate_cmd_replied = False
                self._last_case_unlock_sent = dict(cached_payload)
                payload = dict(cached_payload)
                target_iface = int(payload.pop("_iface", INTERFACE_DONATE2))
                self._record(
                    "PROBE",
                    f"новая общая команда Donate2->Cases из другого потока (id={target_iface}): {_compact_json(payload)}",
                )
                self._send_json(api, target_iface, payload)
                self._next_action_at = now + 0.68
                return

            candidates = self._ordered_case_unlock_candidates()
            if self._case_unlock_idx >= len(candidates):
                self._record(
                    "WARN",
                    f"проверены все {len(candidates)} команд Donate2->Cases, окно Cases (73) не открылось -> пробуем 73 {{'t':1}} и прямой спин",
                )
                if self._donate_open:
                    self._send_json(api, INTERFACE_DONATE2, dict(CLOSE_JSON))
                    self._donate_open = False
                self._send_json(api, INTERFACE_CASES, {"t": 1}, "interface_case_open")
                if not self._tried_direct_spin:
                    self._tried_direct_spin = True
                    self._allow_direct_spin_once = True
                    self._enter("case_open_spin", delay=0.35)
                elif self.goal != "holiday_dodge" and self._spins_since_reward_check > 0:
                    self._enter_reward_sweep(api)
                else:
                    replies_info = f" (ответы 127: {', '.join(self._donate_cmd_replies[:6])})" if self._donate_cmd_replies else ""
                    self._finish(
                        api,
                        fail_stage="case_unlock",
                        fail_reason=f"не удалось открыть меню «Кейсы» (73) из /donate (127): проверено {len(candidates)} команд, ответ 73 не получен{replies_info}",
                    )
                return
            # Refresh `/donate` if it closed OR after 8 consecutive silent probes (in case a tab command
            # closed `127` server-side without emitting `127 {"c": 1}`).
            if not self._donate_open or (self._case_silent_probes >= 8 and self._case_donate_reopens < 20):
                if self._donate_open:
                    self._send_json(api, INTERFACE_DONATE2, dict(CLOSE_JSON))
                    self._donate_open = False
                self._case_silent_probes = 0
                if self._case_donate_reopens < 20:
                    self._case_donate_reopens += 1
                    self._enter(
                        "case_open_donate",
                        delay=0.45,
                        detail=f"переоткрытие /donate #{self._case_donate_reopens} (кандидат {self._case_unlock_idx + 1}/{len(candidates)})",
                    )
                elif not self._tried_direct_spin:
                    self._tried_direct_spin = True
                    self._allow_direct_spin_once = True
                    self._enter("case_open_spin", delay=0.25)
                elif self.goal != "holiday_dodge" and self._spins_since_reward_check > 0:
                    self._enter_reward_sweep(api)
                else:
                    self._finish(
                        api,
                        fail_stage="case_unlock",
                        fail_reason="меню /donate (127) закрывалось при переходе в «Кейсы», окно 73 не получено",
                    )
                return
            raw_candidate = dict(candidates[self._case_unlock_idx])
            self._case_unlock_idx += 1
            self._case_silent_probes += 1
            self._donate_cmd_replied = False
            self._last_case_unlock_sent = dict(raw_candidate)
            payload = dict(raw_candidate)
            target_iface = int(payload.pop("_iface", INTERFACE_DONATE2))
            self._record(
                "PROBE",
                f"кандидат {self._case_unlock_idx}/{len(candidates)} для «Кейсы» (id={target_iface}): {_compact_json(payload)}",
            )
            self._send_json(api, target_iface, payload)
            # Live CBT2 logcat (`cbt2_donate.txt:2796->2816, 3640->3650`) shows `127 -> 73` takes ~590 ms;
            # wait 0.68s so we never overwrite a valid response, while `awaited_arrived` wakes in 0ms on `73` or `cmd` reject.
            self._next_action_at = now + 0.68
            return

        if self.state == "holiday_reward_prepare":
            if self._retries == 0:
                if self._cases_open:
                    self._send_json(api, INTERFACE_CASES, {"t": 4, "d": 1}, "interface_case_close")
                    self._cases_open = False
                if self._reward_open:
                    self._send_json(api, INTERFACE_REWARD, dict(CLOSE_JSON), "interface_close_reward")
                    self._reward_open = False
                self._retries = 1
                self._phase_started_at = now
                self._next_action_at = now + 0.55
                return
            elapsed = now - self._phase_started_at
            if self._donate_open:
                if (
                    self.cases_opened < self.max_cases
                    and self._holiday_bc_resyncs < 3
                    and self.bc_balance >= HOLIDAY_CASE_X1_BC
                ):
                    self._send_json(api, INTERFACE_DONATE2, dict(CLOSE_JSON))
                    self._donate_open = False
                    self._holiday_bc_resyncs += 1
                    self.bc_exhausted = False
                    self._record("INFO", f"127 подтвердил пополнение до {self.bc_balance} BC -> повторяем кейсы (синхронизация {self._holiday_bc_resyncs}/3)")
                    self._enter_cases_flow(api, delay=0.35, reset_candidates=True)
                    return
                self._send_json(api, INTERFACE_DONATE2, dict(CLOSE_JSON))
                self._donate_open = False
                self._enter("holiday_reward_open", delay=0.2)
                return
            if elapsed >= 0.55 and self._retries == 1:
                self._send_chat(api, "/donate", note="проверка актуального остатка BC перед /reward")
                self._retries = 2
                self._next_action_at = now + 0.65
                return
            if elapsed >= 1.2:
                self._enter("holiday_reward_open", delay=0.2)
            return

        if self.state == "holiday_reward_open":
            if self._retries == 0:
                self._holiday_reward_seq_start = self._reward_seq
                self._send_chat(api, "/reward", note="проверка неclaimed-наград Dodge (только чтение)")
                self._retries = 1
                self._phase_started_at = now
                self._next_action_at = now + 0.2
                return
            if self._reward_open and self._reward_seq > self._holiday_reward_seq_start:
                rewards = list(self._rewards)
                self.reward_items_total = len(rewards)
                self.reward_sample_names = [item.get("name", "") for item in rewards[:8] if item.get("name")]
                self.dodge_count = sum(
                    1 for item in rewards
                    if is_dodge_tomahawk_reward(item.get("name", ""), item.get("raw"))
                )
                self.dodge_won = self.dodge_count > 0
                self.reward_verified = True
                self._send_json(api, INTERFACE_REWARD, dict(CLOSE_JSON), "interface_close_reward")
                self._reward_open = False
                self._finish(api)
                return
            elapsed = now - self._phase_started_at
            if self._retries == 1 and elapsed >= 1.8:
                self._holiday_reward_seq_start = self._reward_seq
                self._send_chat(api, "/reward", note="повторная проверка /reward (только чтение)")
                self._retries = 2
                self._next_action_at = now + 0.2
                return
            if elapsed >= 3.6:
                self._record("WARN", "не получен список 74 после /reward; используем только наблюдение результата 73")
                self._finish(api)
            return

        if self.state == "case_open_spin":
            if self._info_dialog_open:
                self._record("INFO", "закрываем обучающее/побочное окно InfoDialog (108) над меню кейсов")
                self._send_json(api, INTERFACE_INFO_DIALOG, dict(INFO_DIALOG_CANCEL_VIP_365))
                self._send_json(api, INTERFACE_INFO_DIALOG, dict(CLOSE_JSON))
                self._info_dialog_open = False
                self._next_action_at = now + 0.3
                return
            if self._unexpected_open_interface is not None:
                uid = self._unexpected_open_interface
                self._unexpected_open_interface = None
                self._close_unexpected_interface(api, uid)
                self._record("INFO", f"закрываем обучающее окно кейсов id={uid}; меню 73 сохраняем")
                self._next_action_at = now + 0.3
                return
            if self.goal == "holiday_dodge":
                if self._pending_case_prizes is not None:
                    self._allow_direct_spin_once = False
                    self._enter("case_collect", delay=0.18)
                    return
                if self.bc_exhausted:
                    has_free_holiday = self._free_cases.get(HOLIDAY_HEART_CASE_ID, 0) > 0
                    can_try_single = (
                        self._holiday_spin_mode == "type1_x10"
                        and (
                            self._estimated_bc_balance is None
                            or self._estimated_bc_balance >= HOLIDAY_CASE_X1_BC
                            or has_free_holiday
                        )
                    )
                    if can_try_single:
                        self.bc_exhausted = False
                        self._retries = 0
                        self._phase_started_at = now
                        self._record("INFO", "сервер отверг x10 -> пробуем type=1 одиночным открытием")
                    elif has_free_holiday and self._holiday_free_retries < 3:
                        self.bc_exhausted = False
                        self._holiday_free_retries += 1
                        self._retries = 0
                        self._phase_started_at = now
                        self._record("INFO", f"сервер сообщил о нехватке BC; повтор бесплатного кейса #{self._holiday_free_retries}/3")
                    elif self.cases_opened > 0:
                        self._enter("holiday_reward_prepare", delay=0.2)
                        return
                    else:
                        self._finish(
                            api,
                            fail_stage="case_open_spin",
                            fail_reason="недостаточно BC для открытия «КЕЙС: СЕРДЦЕ ПРАЗДНИКА»",
                        )
                        return
                case_id = self._pick_spin_case_id()
                if case_id is None:
                    self._finish(
                        api,
                        fail_stage=None if self.cases_opened > 0 else "case_open_spin",
                        fail_reason=(
                            None
                            if self.cases_opened > 0
                            else "недостаточно BC для открытия «КЕЙС: СЕРДЦЕ ПРАЗДНИКА»"
                        ),
                    )
                    return
                if not self._cases_open and not self._allow_direct_spin_once:
                    self._enter_cases_flow(api, delay=0.35, reset_candidates=True)
                    return
                if self._retries == 0:
                    if self._reward_open:
                        self._send_json(api, INTERFACE_REWARD, dict(CLOSE_JSON), "interface_close_reward")
                        self._reward_open = False
                    self._pending_case_prizes = None
                    spin_type = 0 if self._holiday_spin_mode == "type1_x10" else 1
                    self._last_spin_type = spin_type
                    self._last_spin_case_id = case_id
                    self._send_json(
                        api,
                        INTERFACE_CASES,
                        {"t": 2, "cs": case_id, "type": spin_type},
                        "interface_case_open",
                    )
                    self._retries = 1
                    self._phase_started_at = now
                    self._next_action_at = now + 0.25
                    return
                elapsed = now - self._phase_started_at
                if self._retries == 1 and elapsed >= 1.6 and self._last_spin_type == 1 and self._holiday_spin_mode == "unknown":
                    self._holiday_x10_exhausted = True
                    self._last_spin_type = 0
                    self._record("INFO", "type=1 не подтвердился за 1.6с -> резервное открытие type=0")
                    self._send_json(
                        api,
                        INTERFACE_CASES,
                        {"t": 2, "cs": self._last_spin_case_id, "type": 0},
                        "interface_case_open",
                    )
                    self._retries = 2
                    self._phase_started_at = now
                    self._next_action_at = now + 0.3
                    return
                if elapsed >= 3.4:
                    was_direct = self._allow_direct_spin_once
                    self._allow_direct_spin_once = False
                    self._cases_open = False
                    exhausted_all_candidates = (
                        was_direct
                        and _get_cached_case_unlock_payload() is None
                        and self._case_unlock_idx >= len(DONATE2_OPEN_CASES_CANDIDATES)
                    )
                    if not exhausted_all_candidates and self._case_reopen_attempts < 2:
                        self._case_reopen_attempts += 1
                        self._enter_cases_flow(
                            api,
                            delay=0.45,
                            reset_candidates=(_get_cached_case_unlock_payload() is not None),
                        )
                    elif self.cases_opened > 0:
                        self._enter("holiday_reward_prepare", delay=0.2)
                    else:
                        replies_info = f" (ответы 127: {', '.join(self._donate_cmd_replies[:6])})" if self._donate_cmd_replies else ""
                        if was_direct and _get_cached_case_unlock_payload() is None:
                            self._finish(
                                api,
                                fail_stage="case_unlock",
                                fail_reason=(
                                    f"меню «Кейсы» (73) не открылось из /donate (127) после {self._case_unlock_idx} кандидатов"
                                    f"{replies_info}, прямой запрос прокрутки 73 также проигнорирован"
                                ),
                            )
                        else:
                            self._finish(
                                api,
                                fail_stage="case_open_spin",
                                fail_reason=f"сервер не ответил призом (73 pr) на открытие кейса cs={self._last_spin_case_id}",
                            )
                return
            if self.known_level >= self.target_level:
                self._finish(api)
                return
            if self._pending_case_prizes is not None:
                _set_cached_case_spin_type(self._last_spin_type, self.data_dir)
                self._allow_direct_spin_once = False
                self._enter("case_collect", delay=0.2)
                return
            # If `type: 1` reported insufficient BC before spin type was verified (e.g. if `1` meant x10=1000 BC),
            # retry once with `type: 0` (`x1 = 100 BC`) before declaring BC exhausted.
            if (
                self.bc_exhausted
                and _get_cached_case_spin_type() is None
                and self._retries == 1
                and self._last_spin_type == 1
            ):
                self.bc_exhausted = False
                self._last_spin_type = 0
                self._record("INFO", "на type=1 сервер сообщил о нехватке BC -> пробуем одиночное открытие type=0 (100 BC)")
                self._send_json(
                    api,
                    INTERFACE_CASES,
                    {"t": 2, "cs": self._last_spin_case_id, "type": 0},
                    "interface_case_open",
                )
                self._retries = 2
                self._phase_started_at = now
                self._next_action_at = now + 0.3
                return
            case_id = self._pick_spin_case_id()
            if case_id is None:
                if self._spins_since_reward_check > 0:
                    self._enter_reward_sweep(api)
                else:
                    self._finish(
                        api,
                        fail_stage="case_open_spin",
                        fail_reason=(
                            f"недостаточно BC для открытия «Кейса Бомжа» (открыто кейсов: {self.cases_opened})"
                            if self.bc_exhausted
                            else f"достигнут лимит {self.max_cases} кейсов"
                        ),
                    )
                return
            if not self._cases_open and not self._allow_direct_spin_once:
                self._enter_cases_flow(api, delay=0.35, reset_candidates=True)
                return
            if self._retries == 0:
                if self._reward_open:
                    self._send_json(api, INTERFACE_REWARD, dict(CLOSE_JSON), "interface_close_reward")
                    self._reward_open = False
                self._pending_case_prizes = None
                cached_spin = _get_cached_case_spin_type()
                spin_type = cached_spin if cached_spin is not None else 1
                self._last_spin_type = spin_type
                self._last_spin_case_id = case_id
                self._send_json(
                    api,
                    INTERFACE_CASES,
                    {"t": 2, "cs": case_id, "type": spin_type},
                    "interface_case_open",
                )
                self._retries = 1
                self._next_action_at = now + 0.25
                return
            elapsed = now - self._phase_started_at
            if self._retries == 1 and elapsed >= 1.6:
                alt_type = 0 if self._last_spin_type == 1 else 1
                self._last_spin_type = alt_type
                self._record("INFO", f"нет ответа 73 pr за 1.6с -> пробуем альтернативный type={alt_type}")
                self._send_json(
                    api,
                    INTERFACE_CASES,
                    {"t": 2, "cs": self._last_spin_case_id, "type": alt_type},
                    "interface_case_open",
                )
                self._retries = 2
                self._next_action_at = now + 0.3
                return
            if elapsed >= 3.4:
                was_direct = self._allow_direct_spin_once
                self._allow_direct_spin_once = False
                self._cases_open = False
                self._record(
                    "WARN",
                    f"сервер не прислал приз кейса (73 pr) за 3.4с (direct={was_direct}, попытка переоткрытия {self._case_reopen_attempts + 1}/2)",
                )
                exhausted_all_candidates = (
                    was_direct
                    and _get_cached_case_unlock_payload() is None
                    and self._case_unlock_idx >= len(DONATE2_OPEN_CASES_CANDIDATES)
                )
                if not exhausted_all_candidates and self._case_reopen_attempts < 2:
                    self._case_reopen_attempts += 1
                    self._enter_cases_flow(
                        api,
                        delay=0.45,
                        reset_candidates=(_get_cached_case_unlock_payload() is not None),
                    )
                elif self._spins_since_reward_check > 0:
                    self._enter_reward_sweep(api)
                else:
                    replies_info = f" (ответы 127: {', '.join(self._donate_cmd_replies[:6])})" if self._donate_cmd_replies else ""
                    if was_direct and _get_cached_case_unlock_payload() is None:
                        self._finish(
                            api,
                            fail_stage="case_unlock",
                            fail_reason=(
                                f"меню «Кейсы» (73) не открылось из /donate (127) после {self._case_unlock_idx} кандидатов"
                                f"{replies_info}, прямой запрос прокрутки 73 также проигнорирован"
                            ),
                        )
                    else:
                        self._finish(
                            api,
                            fail_stage="case_open_spin",
                            fail_reason=f"сервер не ответил призом (73 pr) на открытие кейса cs={self._last_spin_case_id} (type=1 и type=0)",
                        )
            return

        if self.state == "case_collect":
            if self._info_dialog_open:
                self._record("INFO", "закрываем обучающее/побочное окно InfoDialog (108) перед подтверждением наград кейса")
                self._send_json(api, INTERFACE_INFO_DIALOG, dict(INFO_DIALOG_CANCEL_VIP_365))
                self._send_json(api, INTERFACE_INFO_DIALOG, dict(CLOSE_JSON))
                self._info_dialog_open = False
                self._next_action_at = now + 0.3
                return
            if self._unexpected_open_interface is not None:
                uid = self._unexpected_open_interface
                self._unexpected_open_interface = None
                self._close_unexpected_interface(api, uid)
                self._record("INFO", f"закрываем обучающее окно кейсов id={uid} перед подтверждением результата")
                self._next_action_at = now + 0.3
                return
            prizes = self._pending_case_prizes or []
            self._pending_case_prizes = None
            if self.goal == "holiday_dodge":
                spin_size = len(prizes)
                used_free_case = self._free_cases.get(self._last_spin_case_id, 0) > 0
                if used_free_case:
                    self._free_cases[self._last_spin_case_id] = max(
                        0, self._free_cases[self._last_spin_case_id] - 1
                    )
                    self.bc_exhausted = False
                    self._holiday_free_retries = 0
                if spin_size >= 2:
                    self._holiday_spin_mode = "type1_x10"
                    spin_cost = HOLIDAY_CASE_X10_DISCOUNT_BC if self.x10_opens == 0 else HOLIDAY_CASE_X10_FULL_BC
                    self.x10_opens += 1
                    self._holiday_x10_exhausted = False
                elif spin_size == 1:
                    if self._last_spin_type == 1:
                        self._holiday_spin_mode = "type1_x1_fast"
                    spin_cost = HOLIDAY_CASE_X1_BC
                    self.x1_opens += 1
                else:
                    spin_cost = 0
                if not used_free_case and self._estimated_bc_balance is not None:
                    self._estimated_bc_balance = max(0, self._estimated_bc_balance - spin_cost)
                self.cases_opened += 1
                self.total_prizes_rolled += spin_size
                if prizes:
                    self._send_json(
                        api,
                        INTERFACE_CASES,
                        {"t": 3, "bt1": [int(x) for x in prizes]},
                        "interface_case_collect_reward",
                    )
                if self._last_spin_type == 1 and spin_size > 0:
                    # A successful fast open confirms the protocol's type=1 behavior.
                    self._holiday_spin_mode = "type1_x10" if spin_size >= 2 else "type1_x1_fast"
                kind = "x10" if spin_size >= 2 else "x1"
                msg = (
                    f"CBT2: «КЕЙС: СЕРДЦЕ ПРАЗДНИКА» ({kind}) #{self.cases_opened} открыт "
                    f"(призов: {spin_size}, остаток около {self._estimated_bc_balance if self._estimated_bc_balance is not None else '?'} BC)"
                )
                self._record("OK", msg)
                self._note(msg)
                if self.cases_opened >= self.max_cases:
                    self._enter("holiday_reward_prepare", delay=0.2)
                else:
                    self._enter("case_open_spin", delay=0.25)
                return
            used_free_case = False
            if self._free_cases.get(self._last_spin_case_id, 0) > 0 and (
                self.bc_exhausted or self._last_spin_case_id != BUM_CASE_ID
            ):
                self._free_cases[self._last_spin_case_id] = max(
                    0, self._free_cases[self._last_spin_case_id] - 1
                )
                used_free_case = True
            elif self._estimated_bc_balance is not None and self._last_spin_case_id == BUM_CASE_ID:
                self._estimated_bc_balance = max(0, self._estimated_bc_balance - BUM_CASE_COST_BC)
            self.cases_opened += 1
            self._spins_since_reward_check += 1
            if prizes:
                self._send_json(
                    api,
                    INTERFACE_CASES,
                    {"t": 3, "bt1": [int(x) for x in prizes]},
                    "interface_case_collect_reward",
                )
            exp_gained = sum(BUM_CASE_EXP_AWARDS.get(int(pid), 0) for pid in prizes)
            if exp_gained > 0:
                self._pending_exp_points += exp_gained
                self._exp_drops_unclaimed += 1
                msg = (
                    f"CBT2: «Кейс Бомжа» #{self.cases_opened} -> выпало +{exp_gained} EXP "
                    f"(в «Добыче»: {self._pending_exp_points} EXP, забрано: {self.exp_claimed_points}/20 EXP)"
                )
                self._record("OK", msg)
                self._note(msg)
            else:
                bc_note = (
                    f", остаток ~{self._estimated_bc_balance} BC"
                    if (self._estimated_bc_balance is not None and not used_free_case)
                    else ""
                )
                msg = f"CBT2: «Кейс Бомжа» #{self.cases_opened} открыт (приз {prizes} отправлен в «Добычу»{bc_note})"
                self._record("OK", msg)
                self._note(msg)

            needed_exp = max(EXP_FOR_LEVEL_2, self._remaining_exp_for_target())
            should_sweep = (
                self._pending_exp_points >= needed_exp
                or (self._exp_drops_unclaimed > 0 and self._spins_since_reward_check >= 10)
                or self._spins_since_reward_check >= 20
                or not self._can_open_more_cases()
            )
            if should_sweep:
                self._enter_reward_sweep(api, delay=0.35)
            else:
                self._enter("case_open_spin", delay=0.35)
            return

        if self.state == "reward_sweep_prepare":
            # Closing Cases (`73 <- {"t": 4, "d": 1}`) causes CBT2 to automatically re-open Donate2 (`127`)
            # ~145ms later (`cbt2_donate.txt:3939->3945`). Wait for that re-open, then close Donate2 cleanly.
            if self._cases_open:
                self._send_json(api, INTERFACE_CASES, dict(CASE_MENU_CLOSE), "interface_case_menu_close")
                self._cases_open = False
                self._closed_cases_for_sweep = True
                self._next_action_at = now + 0.55
                return
            if (
                self._donate_open
                or self._closed_cases_for_sweep
                or self._info_dialog_open
                or self._congratulate_open
                or self._unexpected_open_interface is not None
            ):
                self._closed_cases_for_sweep = False
                self._close_open_menus(api)
                self._enter("reward_sweep_open", delay=0.4)
                return
            self._enter("reward_sweep_open", delay=0.15)
            return

        if self.state == "reward_sweep_open":
            if self._reward_open and self._handled_reward_seq != self._reward_seq:
                self._spins_since_reward_check = 0
                self._enter("reward_sweep_claim")
                return
            if self._retries == 0:
                self._close_open_menus(api)
                self._handled_reward_seq = self._reward_seq
                self._send_chat(api, "/reward", note="сбор EXP из «Добычи»")
                self._retries = 1
                self._next_action_at = now + 0.25
                return
            if self._retries == 1 and now - self._phase_started_at >= 1.8:
                self._close_open_menus(api)
                self._send_chat(api, "/reward", note="повтор открытия /reward для EXP")
                self._retries = 2
                self._next_action_at = now + 0.25
                return
            if now - self._phase_started_at >= 3.6:
                self._finish(
                    api,
                    fail_stage="reward_sweep_open",
                    fail_reason="сервер не открыл /reward (74) для забора EXP после открытия кейсов",
                )
            return

        if self.state == "reward_sweep_claim":
            self._step_claim_rewards(api, allow_unnumbered_vip=False)
            return

        if self.state == "post_reward_score_check":
            self._refresh_score(api, force_rpc=True)
            if self.known_level >= self.target_level:
                self._claim_triggered_exp = False
                self._finish(api)
                return
            wait_needed = 2.4 if self._claim_triggered_exp else 0.65
            if now - self._phase_started_at < wait_needed:
                self._next_action_at = now + 0.2
                return
            if self._claim_triggered_exp:
                exp_lvl = self._exp_justified_max_level()
                if exp_lvl > self.known_level:
                    self.known_level = exp_lvl
                    self._score_confirmed = True
                    self._record(
                        "LEVEL",
                        f"по сумме забранного опыта ({self.exp_claimed_points} EXP, нужно 20 EXP для 3 ур.) -> уровень {self.known_level}",
                    )
                if self.known_level >= self.target_level:
                    self._claim_triggered_exp = False
                    self._finish(api)
                    return
            self._claim_triggered_exp = False
            if not self.vip_claimed and self.vip_skipped_reason is None:
                self._enter("vip_open_donate", delay=0.35)
            elif self._can_open_more_cases():
                self._case_reopen_attempts = 0
                self._enter_cases_flow(api, delay=0.45, reset_candidates=True)
            else:
                bc_info = f", остаток BC={self.bc_balance}" if self.bc_balance is not None else ""
                self._finish(
                    api,
                    fail_stage="post_reward_score_check",
                    fail_reason=(
                        f"после забора наград уровень {self._effective_level()}/{self.target_level} "
                        f"(EXP забрано: {self.exp_claimed_points}/20), но больше нельзя открыть кейсы "
                        f"(BC исчерпаны={self.bc_exhausted}{bc_info}, кейсов={self.cases_opened}/{self.max_cases})"
                    ),
                )
            return

    def _enter_cases_flow(self, api, *, delay: float = 0.45, reset_candidates: bool = True) -> None:
        if self._cases_open:
            self._enter("case_open_spin", delay=max(0.2, delay))
            return
        if reset_candidates:
            self._case_unlock_idx = 0
            self._case_silent_probes = 0
            self._case_donate_reopens = 0
            self._last_case_unlock_sent = None
            self._case_unlock_cached_payload_seen = None
            self._unexpected_open_interface = None
        if self._donate_open:
            self._enter("case_unlock", delay=0.25)
        else:
            self._enter("case_open_donate", delay=delay)

    def _enter_reward_sweep(self, api, *, delay: float = 0.25) -> None:
        self._enter("reward_sweep_prepare", delay=delay)

    def _step_claim_rewards(self, api, *, allow_unnumbered_vip: bool) -> None:
        now = time.monotonic()
        self._refresh_score(api, force_rpc=True)

        if not self.vip_claimed:
            vip_item = self._pick_vip_reward(allow_unnumbered=allow_unnumbered_vip or self.vip_purchased)
            if vip_item is not None:
                prev_seq = self._reward_seq
                self._claim_reward_item(api, vip_item, "vip")
                self._handled_reward_seq = prev_seq
                self._next_action_at = now + 0.45
                return

        if self.known_level < self.target_level:
            exp_item = self._pick_exp_reward()
            if exp_item is not None:
                prev_seq = self._reward_seq
                self._claim_reward_item(api, exp_item, "exp")
                self._claim_triggered_exp = True
                self._handled_reward_seq = prev_seq
                self._next_action_at = now + 0.6
                return

        # Nothing left to claim in /reward right now -> close /reward and verify updated score.
        if self._reward_open:
            self._send_json(api, INTERFACE_REWARD, dict(CLOSE_JSON), "interface_close_reward")
            self._reward_open = False
        self._pending_exp_points = 0
        self._exp_drops_unclaimed = 0
        self._refresh_score(api, force_rpc=True)
        self._enter("post_reward_score_check", delay=0.35)

    def _next_step_after_reward_sweep(self, api) -> None:
        if self._reward_open:
            self._send_json(api, INTERFACE_REWARD, dict(CLOSE_JSON), "interface_close_reward")
            self._reward_open = False
        self._next_step_after_vip_or_cases(api)

    def _next_step_after_vip(self, api, *, delay: float = 0.45) -> None:
        if self.known_level >= self.target_level:
            self._finish(api)
        elif self._can_open_more_cases():
            self._enter_cases_flow(api, delay=delay, reset_candidates=True)
        else:
            self._finish(api)

    def _next_step_after_vip_or_cases(self, api) -> None:
        if not self.vip_claimed and self.vip_skipped_reason is None:
            self._enter("vip_open_donate", delay=0.3)
        elif self.known_level < self.target_level and self._can_open_more_cases():
            self._enter_cases_flow(api, delay=0.45, reset_candidates=True)
        else:
            self._finish(api)

    def summary(self) -> str:
        if not self.enabled:
            return "выключено"
        if self.goal == "holiday_dodge":
            dodge_part = (
                f"🏎 Dodge SRT Tomahawk: {self.dodge_count} шт."
                if self.dodge_count
                else "Dodge SRT Tomahawk: 0"
            )
            spins_part = f"x10: {self.x10_opens}, x1: {self.x1_opens}, кейсов: {self.cases_opened}, призов: {self.total_prizes_rolled}"
            reward_part = (
                f" • /reward: {self.reward_items_total} (проверен)"
                if self.reward_verified
                else " • /reward не проверен"
            )
            if self.state == "done":
                return f"✅ Кейс «Сердце праздника» открыт ({spins_part}) • {dodge_part}{reward_part}"
            if self.state == "partial":
                fail_suffix = (
                    f" • Упал на: {self.failed_stage_label} ({self.failed_reason})"
                    if self.failed_stage_label and self.failed_reason
                    else ""
                )
                return f"⚠️ Кейс «Сердце праздника» ({spins_part}) • {dodge_part}{fail_suffix}"
            if self.state == "idle":
                return f"⏳ {self._idle_reason or 'ожидание спавна персонажа…'}"
            return f"⏳ [{stage_label(self.state, self.goal)}] Кейс «Сердце праздника» ({spins_part}) • {dodge_part}"
        vip_part = (
            "VIP не нужен для перевода"
            if self.goal == "money_transfer"
            else "VIP Silver 365д активен"
            if self.vip_claimed
            else f"VIP пропущен ({self.vip_skipped_reason})"
            if self.vip_skipped_reason
            else "покупка VIP Silver 365д…"
        )
        lvl = self.known_level if self.known_level > 0 else "?"
        exp_note = f", EXP: {self.exp_claimed_points}/20" if self.exp_claimed_points else ""
        if self.state == "done":
            extra = f" (кейсов: {self.cases_opened}{exp_note})" if (
                self.cases_opened or self.exp_claimed_points
            ) else ""
            return f"✅ {vip_part} • Уровень {lvl}/{self.target_level}{extra}"
        if self.state == "partial":
            fail_suffix = (
                f" • Упал на: {self.failed_stage_label} ({self.failed_reason})"
                if self.failed_stage_label and self.failed_reason
                else ""
            )
            return f"⚠️ {vip_part} • Уровень {lvl}/{self.target_level} (кейсов: {self.cases_opened}{exp_note}){fail_suffix}"
        if self.state == "idle":
            return f"⏳ {self._idle_reason or 'ожидание спавна персонажа…'}"
        return f"⏳ [{stage_label(self.state, self.goal)}] {vip_part} • Уровень {lvl}/{self.target_level} (кейсов: {self.cases_opened}{exp_note})"

    def snapshot(self) -> dict | None:
        if not self.enabled:
            return None
        with self._lock:
            trace_copy = list(self._trace)
            failed_stage = self.failed_stage
            failed_stage_label = self.failed_stage_label
            failed_reason = self.failed_reason
            failed_at_utc = self.failed_at_utc
            last_sent = self.last_sent
            last_received = self.last_received
            bc_balance = self.bc_balance
            donate_cmd_replies = list(self._donate_cmd_replies)
        return {
            "enabled": True,
            "goal": self.goal,
            "state": self.state,
            "stage_label": stage_label(self.state, self.goal),
            "autotext_ready": self.is_ready_for_autotext(),
            "vip_purchased": self.vip_purchased,
            "vip_claimed": self.vip_claimed,
            "vip_skipped_reason": self.vip_skipped_reason,
            "bc_exhausted": self.bc_exhausted,
            "bc_balance": bc_balance,
            "level": self.known_level if self.known_level > 0 else None,
            "target_level": self.target_level,
            "cases_opened": self.cases_opened,
            "x10_opens": self.x10_opens,
            "x1_opens": self.x1_opens,
            "holiday_spin_mode": self._holiday_spin_mode,
            "holiday_bc_resyncs": self._holiday_bc_resyncs,
            "total_prizes_rolled": self.total_prizes_rolled,
            "dodge_won": self.dodge_won,
            "dodge_count": self.dodge_count,
            "reward_verified": self.reward_verified,
            "reward_items_total": self.reward_items_total,
            "reward_sample_names": list(self.reward_sample_names),
            "exp_claimed_count": self.exp_claimed_count,
            "exp_claimed_points": self.exp_claimed_points,
            "failed_stage": failed_stage,
            "failed_stage_label": failed_stage_label,
            "failed_reason": failed_reason,
            "failed_at_utc": failed_at_utc,
            "last_sent": last_sent,
            "last_received": last_received,
            "donate_cmd_replies": donate_cmd_replies,
            "trace": trace_copy,
            "summary": self.summary(),
        }
