"""Размер партии «Промо-М67» / «♾ Безлимит» = BOT_MAX, как в первой версии системы.

`promo_batch_limit()` берёт `BOT_MAX` (без него — `PROMO_BATCH_SIZE`): на хостинге с
`BOT_MAX=999` мастер «♾ Безлимит» пишет «Каждая партия — 999 новых аккаунтов», боты
заходят по одному с разрывом `BOT_LAUNCH_GAP_SEC`, а следующая партия стартует только
после наград текущей. Ограничить партию можно тем же `BOT_MAX` в `.env`.
"""
import asyncio
import os
import pathlib
import sys
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from helpers import check, summary
import main


class FakeProcess:
    def poll(self):
        return 1

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 1

    def send_signal(self, sig):
        pass


class Chat:
    type = "private"
    id = 1


class Progress:
    text = "init"

    async def edit_text(self, text, **kwargs):
        self.text = text


with patch.dict("os.environ", {"BOT_MAX": "999"}):
    check("BOT_MAX=999 makes a promo batch of 999 accounts",
          main.promo_batch_limit() == 999, main.promo_batch_limit())
    check("BOT_MAX is not capped by PROMO_BATCH_SIZE any more",
          main.promo_batch_limit() > main.PROMO_BATCH_SIZE, main.promo_batch_limit())

with patch.dict("os.environ", {"BOT_MAX": "2"}):
    check("a smaller BOT_MAX narrows the promo batch",
          main.promo_batch_limit() == 2 and main.slava_limit() == 2, main.promo_batch_limit())

with patch.dict("os.environ", {}, clear=False):
    os.environ.pop("BOT_MAX", None)
    check("without BOT_MAX a promo batch is PROMO_BATCH_SIZE",
          main.promo_batch_limit() == main.PROMO_BATCH_SIZE == 5, main.promo_batch_limit())


async def unlimited_rounds():
    """«Безлимит» на хостинге с BOT_MAX=999 гоняет партии по 999 аккаунтов подряд."""
    batches = []

    async def fake_start(shared, chat, nicks, ip, port, progress):
        batches.append(list(nicks))
        shared["bots"].clear()
        shared["launch_task"] = asyncio.ensure_future(asyncio.sleep(0))
        return progress

    async def fake_collect(shared, launch_task, nicks, ip, port):
        if len(batches) >= 2:
            shared["stop_launch"] = True
        return [{"nick": nick, "status": "error", "rewards": []} for nick in nicks], []

    async def fake_deliver(*args, **kwargs):
        return None

    def next_nicks(ip, port, count):
        index = len(batches) + 1
        return [f"Ivan_Next{index}{number}" for number in range(1, count + 1)]

    with patch.dict("os.environ", {"BOT_MAX": "999"}), \
            patch.object(main, "start_promo_batch", fake_start), \
            patch.object(main, "collect_promo_batch", fake_collect), \
            patch.object(main, "deliver_promo_report", fake_deliver), \
            patch.object(main, "promo_batch_nicks", next_nicks):
        limit = main.promo_batch_limit()
        shared = {"bots": {}, "stop_launch": False}
        pending = [f"Ivan_Test{number}" for number in range(1, limit + 1)]
        await main.run_promo_unlimited(Chat(), shared, "1.2.3.4", 5125,
                                       pending, Progress(), pause_sec=0)
    return batches


BATCHES = asyncio.run(unlimited_rounds())
check("every «Безлимит» batch is BOT_MAX accounts wide",
      [len(batch) for batch in BATCHES] == [999, 999], [len(batch) for batch in BATCHES])
check("the following batch takes fresh nicknames instead of the same ones",
      not set(BATCHES[0]) & set(BATCHES[1]), (BATCHES[0][0], BATCHES[1][0]))

summary()
