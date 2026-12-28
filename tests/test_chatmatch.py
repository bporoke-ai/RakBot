import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from helpers import check, summary
import chatmatch

check("plain line", chatmatch.parse_chat_line("Ivan_Ivanov: привет всем") == ("Ivan_Ivanov", "привет всем"))
check("color codes", chatmatch.parse_chat_line("{FFFF00}Ivan: {ffffff}привет") == ("Ivan", "привет"))
check("rank tag and id", chatmatch.parse_chat_line("[Лидер] Ivan_Petrov (5): надо сделать") == ("Ivan_Petrov", "надо сделать"))
check("spoken suffix", chatmatch.parse_chat_line("Petr_Petrov говорит: эй") == ("Petr_Petrov", "эй"))
check("no colon", chatmatch.parse_chat_line("просто текст") is None)
check("empty body", chatmatch.parse_chat_line("Ivan:  ") is None)
check("empty author", chatmatch.parse_chat_line(": текст") is None)
check("multiline collapsed", chatmatch.parse_chat_line("Ivan: раз\nдва") == ("Ivan", "раз два"))
check("body verbatim", chatmatch.parse_chat_line("A_B: 10:30 сбор") == ("A_B", "10:30 сбор"))

check("command not repeatable", chatmatch.is_repeatable("/help") is False)
check("empty not repeatable", chatmatch.is_repeatable("  ") is False)
check("normal repeatable", chatmatch.is_repeatable("привет") is True)
check("oversized not repeatable", chatmatch.is_repeatable("х" * 241) is False)

# Black Russia local RP, OOC, shouted, and VIP chat formats
check(
    "BR local RP chat '- text (Nick)[id]'",
    chatmatch.parse_chat_line("- привет всем рядом (Target_Player)[42]") == ("Target_Player", "привет всем рядом"),
)
check(
    "BR colored local RP chat",
    chatmatch.parse_chat_line("{FFFFFF}- {FFFF00}ку пацаны: сбор в 10:30 {FFFFFF}(Target_Player)[7]")
    == ("Target_Player", "ку пацаны: сбор в 10:30"),
)
check(
    "BR OOC double-parens chat",
    chatmatch.parse_chat_line("(( Target_Player[42]: здарова ))") == ("Target_Player", "здарова"),
)
check(
    "BR shouted chat with id before verb",
    chatmatch.parse_chat_line("Target_Player[42] крикнул: всем стоять!") == ("Target_Player", "всем стоять!"),
)
check(
    "BR said chat with id after verb",
    chatmatch.parse_chat_line("Target_Player сказал[12]: идём за мной") == ("Target_Player", "идём за мной"),
)
check(
    "BR VIP tag chat",
    chatmatch.parse_chat_line("{FFFFFF}[Platinum VIP] Target_Player[512]: тест вип") == ("Target_Player", "тест вип"),
)

# Autotext validation (`/v <text>` VIP chat & chat commands vs bare `/cmd`)
check("autotext plain allowed", chatmatch.is_allowed_autotext("Всем привет!") is True)
check("autotext /v with body allowed", chatmatch.is_allowed_autotext("/v Куплю бизнес на ЗБТ2") is True)
check("autotext /s with body allowed", chatmatch.is_allowed_autotext("/s Сбор у вокзала!") is True)
check("autotext bare /v rejected", chatmatch.is_allowed_autotext("/v") is False)
check("autotext bare /v spaces rejected", chatmatch.is_allowed_autotext("/v    ") is False)
check("autotext empty rejected", chatmatch.is_allowed_autotext("   ") is False)
check("autotext >240 bytes rejected", chatmatch.is_allowed_autotext("/v " + "я" * 130) is False)

summary()
