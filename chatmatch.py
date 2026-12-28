"""Parse an in-game chat line into (author, body) for «Повтор текста»,
and validate allowed autotext lines (including VIP chat `/v <text>`).
"""
import re

COLOR_RE = re.compile(r"\{[0-9A-Fa-f]{6,8}\}")
TAG_RE = re.compile(r"^\s*(?:\[[^\[\]]{1,28}\]\s*)+")
ID_TOKEN_RE = re.compile(r"\s*[\(\[]\d{1,6}[\)\]]\s*")
SPOKEN_RE = re.compile(
    r"\s+(?:говорит|сказал[аи]?|пишет|кричит|крикнул[аи]?|шепчет|прошептал[аи]?|shouts|says|whispers)\s*$",
    re.IGNORECASE,
)
# Black Russia local IC chat: `- текст (Nick_Name)[123]` or `- текст (Nick_Name)`
BR_LOCAL_CHAT_RE = re.compile(
    r"^[-–—]\s*(.+?)\s*[\(\[]([A-Za-z0-9_]{2,32})[\)\]](?:\s*[\(\[]\d{1,6}[\)\]])?\s*$"
)
# Black Russia Non-RP local chat (`/n` / `/b`): `(( Nick_Name[123]: текст ))`
BR_OOC_WRAP_RE = re.compile(r"^\(\(\s*(.+?)\s*\)\)$")
LINE_RE = re.compile(r"^([^:]{1,64}?)\s*:\s*(.+)$")

# Allowed in-game chat message commands for Autotext (`/v текст`, `/s текст`, `/n текст`, etc.)
ALLOWED_CHAT_CMD_RE = re.compile(
    r"^/(?:v|vr|vip|s|b|n|me|do|try|todo|w|c|f|fn|r|rn|fam|ad)\s+\S",
    re.IGNORECASE,
)


def _clean_author(raw_author: str) -> str:
    author = TAG_RE.sub("", raw_author).strip()
    # Strip spoken verb and numeric player ID in either order (e.g. `Nick[12] крикнул` or `Nick говорит (12)`)
    for _ in range(2):
        author = SPOKEN_RE.sub("", author).strip()
        author = ID_TOKEN_RE.sub(" ", author).strip()
        author = TAG_RE.sub("", author).strip()
    return author


def parse_chat_line(message):
    """(author, body) with decorations stripped, or None when unparsable."""
    text = COLOR_RE.sub(" ", str(message or "")).replace("\n", " ")
    text = " ".join(text.split())
    if not text:
        return None

    # 1. Black Russia local speech: `- текст (Nick_Name)[123]`
    local_match = BR_LOCAL_CHAT_RE.match(text)
    if local_match:
        body = local_match.group(1).strip()
        author = local_match.group(2).strip()
        if author and body:
            return author, body

    # 2. Unwrap Non-RP `(( ... ))` wrapper if present
    ooc_match = BR_OOC_WRAP_RE.match(text)
    if ooc_match:
        text = ooc_match.group(1).strip()

    # 3. Standard `Author: body` (with optional `[VIP]`, `[123]`, `говорит`/`крикнул`)
    match = LINE_RE.match(text)
    if not match:
        return None
    author = _clean_author(match.group(1))
    body = match.group(2).strip()
    if not author or not body:
        return None
    return author, body


def is_repeatable(body, limit=240):
    """Chat commands and oversized lines are not repeated."""
    text = str(body or "").strip()
    if not text or text.startswith("/"):
        return False
    return len(text.encode("utf-8")) <= limit


def is_allowed_autotext(text, limit=240) -> bool:
    """Allow plain chat texts and safe in-game chat commands such as `/v <текст>`."""
    if not isinstance(text, str):
        return False
    cleaned = text.strip()
    if not cleaned or len(cleaned.encode("utf-8")) > limit:
        return False
    if not cleaned.startswith("/"):
        return True
    return bool(ALLOWED_CHAT_CMD_RE.match(cleaned))
