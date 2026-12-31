import sys, pathlib
from tempfile import TemporaryDirectory
from unittest.mock import patch
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from helpers import check, summary
import main
import rakbot

# parse_nick_lines: формат Name_Surname, длина ≤ 32, дубли, порядок
nicks, bad = main.parse_nick_lines("Ivan_Ivanov\nPetr_Petrov\nIvan_Ivanov")
check("nicks parsed", nicks == ["Ivan_Ivanov", "Petr_Petrov"] and bad is None, (nicks, bad))

nicks, bad = main.parse_nick_lines("Destructiv_Destructiv\nMaria_Smirnova")
check("long Name_Surname ok", nicks == ["Destructiv_Destructiv", "Maria_Smirnova"] and bad is None, (nicks, bad))

nicks, bad = main.parse_nick_lines("Aaaaaaaaaaaaaaaaaaaaa_Bbbbbbbbbb")
check("32-char nick ok", nicks == ["Aaaaaaaaaaaaaaaaaaaaa_Bbbbbbbbbb"] and bad is None, (nicks, bad))

nicks, bad = main.parse_nick_lines("Aaaaaaaaaaaaaaaaaaaaa_Bbbbbbbbbbb")
check("33-char nick rejected", nicks == [] and bad == "Aaaaaaaaaaaaaaaaaaaaa_Bbbbbbbbbbb", (nicks, bad))

nicks, bad = main.parse_nick_lines("Aaa_Bbb_Ccc")
check("multi-underscore rejected", nicks == [] and bad == "Aaa_Bbb_Ccc", (nicks, bad))

nicks, bad = main.parse_nick_lines("Ivan_Ivanov\nBadNick\nPetr_Petrov")
check("bad token reported", nicks == [] and bad == "BadNick", (nicks, bad))

nicks, bad = main.parse_nick_lines("Ivan_Ivanov\n\n  \nPetr_Petrov")
check("blank lines skipped", nicks == ["Ivan_Ivanov", "Petr_Petrov"] and bad is None, (nicks, bad))

nicks, bad = main.parse_nick_lines("ivan_ivanov\nIvan_Ivanov")
check("dedupe casefold", nicks == ["ivan_ivanov"] and bad is None, (nicks, bad))

# nick_tokens: JSON-список, JSON-объект со списком, маппинг {ник: что-то}, plain text
check("json list", main.nick_tokens('["A_B", "C_D"]') == ["A_B", "C_D"],
      main.nick_tokens('["A_B", "C_D"]'))
check("json dict with list", main.nick_tokens('{"nicks": ["A_B", "C_D"]}') == ["A_B", "C_D"],
      main.nick_tokens('{"nicks": ["A_B", "C_D"]}'))
check("json nick mapping", main.nick_tokens('{"A_B": 1, "C_D": {"x": 2}}') == ["A_B", "C_D"],
      main.nick_tokens('{"A_B": 1, "C_D": {"x": 2}}'))
check("plain text split", main.nick_tokens("A_B\n\nC_D") == ["A_B", "C_D"], main.nick_tokens("A_B\n\nC_D"))
check("json strings inside", main.nick_tokens('{"list": ["A_B C_D"]}') == ["A_B", "C_D"],
      main.nick_tokens('{"list": ["A_B C_D"]}'))

with TemporaryDirectory() as folder, patch.object(rakbot, "DATA", pathlib.Path(folder)):
    with patch.object(rakbot.secrets, "randbelow", return_value=0):
        used = {"aleksandr_abramov"}
        existing = rakbot.profile_path("127.0.0.1", 5125, "Aleksandr_Avdeev")
        existing.parent.mkdir(parents=True)
        existing.touch()
        nick = rakbot.random_nick("127.0.0.1", 5125, used)
        check("generated name skips reserved nick and existing profile", nick == "Aleksandr_Alekseev", nick)

    nicks = set()
    for _ in range(150):
        nick = rakbot.random_nick("127.0.0.1", 5125, nicks)
        nicks.add(nick.casefold())
        first, last = nick.split("_")
        assert first in rakbot._FIRST_NAMES and last in rakbot._surname_pool()
        assert main.parse_nick_lines(nick) == ([nick], None)
    check("generated batch has 150 valid unique names", len(nicks) == 150)

    with patch.object(rakbot.secrets, "randbelow", return_value=0):
        first = rakbot.random_story_nick("127.0.0.1", 5125, set(), first_name="Ivan")
        surname = first.split("_")[1]
        saved = rakbot.profile_path("127.0.0.1", 5125, f"Petr_{surname.upper()}")
        saved.parent.mkdir(parents=True)
        saved.touch()
        second = rakbot.random_story_nick("127.0.0.1", 5125, set(), first_name="Ivan")
        third = rakbot.random_story_nick("127.0.0.1", 5125, {second.upper()}, first_name="Ivan")
        check("story picks distinct surnames against saved profiles and batch",
              len({nick.split("_")[1].casefold() for nick in (first, second, third)}) == 3)
        check("story keeps first name and ignores other servers' surnames",
              rakbot.random_story_nick("127.0.0.1", 5126, set(), first_name="Ivan") == first)


# ---------- RP-ники: случайные Name_Surname, которых нет на сервере ----------
import re

RP = re.compile(r"[A-Z][a-z]+_[A-Z][a-z]+$")

with TemporaryDirectory() as folder:
    root = pathlib.Path(folder)
    with patch.object(rakbot, "DATA", root):
        pick = lambda busy=(), used=set(), first=None: rakbot.random_rp_nick(
            "127.0.0.1", 5125, used, first_name=first, busy=set(busy))
        nicks = [pick() for _ in range(60)]
        check("rp nick looks like Name_Surname", all(RP.fullmatch(nick) for nick in nicks),
              [nick for nick in nicks if not RP.fullmatch(nick)][:3])
        check("rp nick fits the 32 char limit", all(len(nick) <= 32 for nick in nicks))
        check("rp nick parts come from the RP name lists",
              all(nick.split("_")[0] in rakbot._FIRST_NAMES and nick.split("_")[1] in rakbot._surname_pool()
                  for nick in nicks))
        check("rp pools include diminutive names and uncommon surnames",
              "Sasha" in rakbot._FIRST_NAMES and "Leonid" in rakbot._FIRST_NAMES
              and "Perevragin" in rakbot._surname_pool() and "Regehenov" in rakbot._surname_pool())
        check("rp nicks are random, not a walk down the list", len(set(nicks)) > 40, len(set(nicks)))

        batch, used = [], set()
        for _ in range(12):
            nick = rakbot.random_rp_nick("127.0.0.1", 5125, used, busy={"Ivan_Petrov"})
            used.add(nick.casefold())
            batch.append(nick)
        check("rp batch never repeats a nickname", len(set(batch)) == 12, batch)
        check("rp batch avoids players who are online now", "Ivan_Petrov" not in batch, batch)

        (root / "profiles" / "127.0.0.1_5125_Petr_Smirnov").mkdir(parents=True)
        (root / "profiles" / "127.0.0.1_5125_Petr_Smirnov" / "account.json").write_text("{}")
        check("saved_rp_nicks reads this endpoint only",
              rakbot.saved_rp_nicks("127.0.0.1", 5125) == {"petr_smirnov"}
              and rakbot.saved_rp_nicks("127.0.0.1", 5126) == set())
        local = [rakbot.random_rp_nick("127.0.0.1", 5125, set()) for _ in range(40)]
        check("rp nick never reuses a registered profile or its surname",
              "Petr_Smirnov" not in local and "Smirnov" not in {nick.split("_")[1] for nick in local},
              local[:5])
        # регрессия: списки занятых ников лежат в нижнем регистре, а фамилия в нике — с большой
        wide = [rakbot.random_rp_nick("127.0.0.1", 5125, set()) for _ in range(300)]
        clash = [nick for nick in wide if nick.endswith("_Smirnov")]
        check("rp nick ignores the case of a registered surname", not clash, clash[:3])
        drawn = []
        for _ in range(20):
            drawn.append(rakbot.random_rp_nick("127.0.0.1", 5125, set(drawn), busy={"Ivan_Petrov"}))
        check("rp nick keeps the surname of every nickname in the batch unique",
              len({nick.split("_")[1] for nick in drawn}) == len(drawn), drawn[:5])
        check("rp nick keeps the requested first name",
              all(nick.startswith("Ivan_") for nick in
                  [rakbot.random_rp_nick("127.0.0.1", 5125, set(), first_name="Ivan") for _ in range(5)]))
        try:
            rakbot.random_rp_nick("127.0.0.1", 5125, set(), first_name="ХочуЛото")
            check("rp nick rejects a non RP first name", False, "no error")
        except ValueError:
            check("rp nick rejects a non RP first name", True)

    with patch.object(rakbot, "_FIRST_NAMES", ("Ivan",)), patch.object(rakbot, "_SURNAMES", ("Petrov",)), \
            patch.object(rakbot, "_surname_pool", lambda: ("Petrov",)):
        try:
            rakbot.random_rp_nick("127.0.0.1", 5125, {"ivan_petrov"}, busy={"Ivan_Petrov"})
            check("rp nick raises when every name is taken", False, "no error")
        except ValueError:
            check("rp nick raises when every name is taken", True)

check("random_nick skips online players too",
      "Ivan_Petrov" not in [rakbot.random_nick("127.0.0.2", 5125, set(), busy={"Ivan_Petrov"})
                            for _ in range(30)])


def samp_reply(*players):
    import struct
    body = b"SAMP\x05\x00\x00\x01\x00"
    for pid, nick in players:
        raw = nick.encode()
        body += struct.pack("<H", pid) + bytes([len(raw)]) + raw + struct.pack("<I", pid)
    return body


check("samp query reply is read for RP names",
      rakbot._samp_query_names(samp_reply((1, "Ivan_Petrov"), (2, "Petr_Sidorov")))
      == {"ivan_petrov", "petr_sidorov"}, rakbot._samp_query_names(samp_reply((1, "Ivan_Petrov"))))
check("samp query ignores non RP names and junk",
      rakbot._samp_query_names(samp_reply((1, "NoNick"), (2, "Alex_Jones_99"))) == set()
      and rakbot._samp_query_names(b"SAMP\xff\xff\xff\xff") == set()
      and rakbot._samp_query_names(b"") == set())
with patch.object(rakbot.socket, "socket", side_effect=OSError("blocked")):
    check("an unreachable server just means no online list",
          rakbot.server_online_nicks("203.0.113.9", 7777) == set())

summary()