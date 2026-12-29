"""Партия «Промо-М67» / «♾ Безлимит» всегда ≤ 40 аккаунтов, даже при большом BOT_MAX.

Регрессия: `promo_batch_limit()` возвращал сам `BOT_MAX`, поэтому на хостинге с
`BOT_MAX=999` «♾ Безлимит» ставил в очередь 999 клиентов как «одну партию».
Очередь никогда не доходила до игры (RAM-защита и кик сервера), а в статусе было
`Запущено процессов: 0/999` / `В очереди: 999`.
"""
import asyncio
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
    check("BOT_MAX=999 still keeps a promo batch at forty",
          main.promo_batch_limit() == main.PROMO_BATCH_SIZE == 40, main.promo_batch_limit())

with patch.dict("os.environ", {"BOT_MAX": "2"}):
    check("a smaller BOT_MAX narrows the promo batch",
          main.promo_batch_limit() == 2 and main.slava_limit() == 2, main.promo_batch_limit())

with patch.dict("os.environ", {}, clear=False):
    import os
    os.environ.pop("BOT_MAX", None)
    check("without BOT_MAX a promo batch is forty",
          main.promo_batch_limit() == 40, main.promo_batch_limit())


async def unlimited_rounds():
    """«Безлимит» на хостинге с BOT_MAX=999 запускает партии по сорок аккаунтов."""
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
check("every «Безлимит» batch stays at forty accounts with BOT_MAX=999",
      [len(batch) for batch in BATCHES] == [40, 40], [len(batch) for batch in BATCHES])
check("the following batch takes fresh nicknames instead of the same ones",
      not set(BATCHES[0]) & set(BATCHES[1]), BATCHES)

summary()
