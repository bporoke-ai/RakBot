"""«♾ Безлимит» — промо-М67 партиями по пять новых аккаунтов, пока не нажат «Стоп»."""
import asyncio
import json
import os
import pathlib
import shutil
import sys
import tempfile
from unittest.mock import AsyncMock
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from helpers import check, summary
import main


class FakeProcess:
    def __init__(self, nick):
        self.nick = nick
        self.alive = True

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.alive = False

    def wait(self, timeout=None):
        return 0


class Progress:
    def __init__(self):
        self.texts = []

    async def edit_text(self, text):
        self.texts.append(text)


class Chat:
    type = "private"

    def __init__(self):
        self.sent = []

    def get_bot(self):
        raise AssertionError("the report channel is not part of this test")

    async def send_message(self, text, **kwargs):
        self.sent.append(text)
        return Progress()


async def unlimited_rounds(stop_after=2):
    """Drive run_promo_unlimited with fakes: returns its rounds, reports and shared state."""
    rounds, reports = [], []

    async def fake_start(shared, chat, nicks, ip, port, progress):
        rounds.append(list(nicks))
        shared["bots"].clear()
        for index, nick in enumerate(nicks, 1):
            shared["bots"][index] = {
                "process": FakeProcess(nick), "status": pathlib.Path("status.json"), "nick": nick,
                "endpoint": f"{ip}:{port}", "mode": "auto", "password": main.PROMO_PASSWORD,
                "promo_batch": True, "promo_unlimited": True,
            }
        shared["batch_total"] = len(nicks)
        shared["launch_task"] = asyncio.ensure_future(asyncio.sleep(0))
        return progress

    async def fake_collect(shared, launch_task, nicks, ip, port):
        await launch_task
        rewards = [{"award_id": 1, "name": "300 000 ₽ виртов"}, {"award_id": 12, "name": "Винтовка М-67"}]
        accounts = [{"nick": nick, "status": "ok", "collected": True, "promo_batch": True,
                     "rewards": list(rewards)} for nick in nicks]
        report = main.promo_report_payload(shared, accounts, ip, port)
        if len(rounds) >= stop_after:
            shared["stop_launch"] = True   # «⏹ Остановить всех» нажато во время партии
        return accounts, report

    async def fake_deliver(chat, accounts, report, *, note=None, totals=None):
        reports.append({"note": note, "totals": dict(totals), "report": list(report),
                        "caption": main.promo_caption(list(accounts), note=note, totals=dict(totals))})

    def next_nicks(ip, port, count):
        index = len(rounds) + 1
        return [f"Ivan_Surname{index}{number}" for number in range(1, count + 1)]

    shared = {"bots": {}, "stop_launch": False}
    chat, progress = Chat(), Progress()
    first = [f"Ivan_Surname0{number}" for number in range(1, main.promo_batch_limit() + 1)]
    with patch.object(main, "start_promo_batch", fake_start), \
            patch.object(main, "collect_promo_batch", fake_collect), \
            patch.object(main, "deliver_promo_report", fake_deliver), \
            patch.object(main, "promo_batch_nicks", next_nicks):
        await main.run_promo_unlimited(chat, shared, "80.66.82.19", 7030, first, progress, pause_sec=0)
    return rounds, reports, shared, progress


rounds, reports, shared, progress = asyncio.run(unlimited_rounds())
stopped = [entry["nick"] for entry in shared["bots"].values() if entry["process"].poll() is not None]

check("batch size follows the promo limit (five accounts)",
      rounds and all(len(batch) == main.promo_batch_limit() for batch in rounds), rounds)
check("every next batch goes in with other nicknames",
      len({nick for batch in rounds for nick in batch}) == sum(len(batch) for batch in rounds), rounds)
check("rewards.json comes after every batch of five",
      len(reports) == len(rounds) == 2, (len(reports), len(rounds)))
limit = main.promo_batch_limit()
check("rewards.json keeps growing: all accounts with a reward, not only the last five",
      [len(entry["report"]) for entry in reports] == [limit, limit * 2],
      [len(entry["report"]) for entry in reports])
check("the last rewards.json lists every collected account exactly once",
      [row["nick"] for row in reports[-1]["report"]] == [nick for batch in rounds for nick in batch]
      and len({row["nick"].casefold() for row in reports[-1]["report"]}) == limit * 2,
      [row["nick"] for row in reports[-1]["report"]])
check("every row still carries the server and the password",
      all(row["server"] == "80.66.82.19:7030" and row["password"] == main.PROMO_PASSWORD
          and row["rewards"] == ["300 000 ₽ виртов", "Винтовка М-67"]
          for row in reports[-1]["report"]), reports[-1]["report"][:1])
check("report is marked as an unlimited batch",
      [entry["note"] for entry in reports] == [
          f"♾ Безлимит · партия #1 · 80.66.82.19:7030 · новых с наградой: {limit}",
          f"♾ Безлимит · партия #2 · 80.66.82.19:7030 · новых с наградой: {limit}"],
      [entry["note"] for entry in reports])
check("cumulative totals grow with every batch",
      [(entry["totals"]["rounds"], entry["totals"]["accounts"], entry["totals"]["completed"])
       for entry in reports] == [(1, 5, 5), (2, 10, 10)], [entry["totals"] for entry in reports])
check("the chat sums up the money of all batches",
      "💰 Виртов всего — 3.000.000 ₽" in reports[-1]["caption"], reports[-1]["caption"])
check("the chat sums up the weapon of all batches",
      "🔫 Выпало оружие — М-67 × 10" in reports[-1]["caption"]
      and "♾ За запуск · партий: 2 · новых аккаунтов: 10 · с наградой: 10" in reports[-1]["caption"],
      reports[-1]["caption"])
check("the first report only knows its own five accounts",
      "💰 Виртов всего — 1.500.000 ₽" in reports[0]["caption"]
      and "🔫 Выпало оружие — М-67 × 5" in reports[0]["caption"], reports[0]["caption"])
check("«Стоп» ends the loop without starting another batch",
      shared["stop_launch"] is True and len(rounds) == 2, (shared.get("stop_launch"), len(rounds)))
check("clients of a finished batch are stopped before the next one",
      len(stopped) == main.promo_batch_limit(), stopped)
check("the progress message ends with the run summary",
      "Безлимит остановлен" in progress.texts[-1] and "Партий: 2" in progress.texts[-1], progress.texts[-1:])
check("launch counters are released when the loop ends",
      shared["batch_queue_settled"] is True and shared["batch_pending_count"] == 0
      and shared["promo_loop"] is None, shared)


async def aborted_round():
    """A batch cut short by «Стоп» without a single reward must not spam the chat."""
    sent = []

    async def fake_start(shared, chat, nicks, ip, port, progress):
        shared["bots"].clear()
        shared["launch_task"] = asyncio.ensure_future(asyncio.sleep(0))
        shared["stop_launch"] = True
        return progress

    async def fake_collect(shared, launch_task, nicks, ip, port):
        return [{"nick": nick, "status": "error", "rewards": []} for nick in nicks], []

    async def fake_deliver(chat, accounts, report, *, note=None, totals=None):
        sent.append(note)

    shared = {"bots": {}, "stop_launch": False}
    with patch.object(main, "start_promo_batch", fake_start), \
            patch.object(main, "collect_promo_batch", fake_collect), \
            patch.object(main, "deliver_promo_report", fake_deliver):
        await main.run_promo_unlimited(Chat(), shared, "80.66.82.19", 7030, ["Ivan_Almov"],
                                       Progress(), pause_sec=0)
    return sent


check("a stopped batch without a single reward is not reported",
      asyncio.run(aborted_round()) == [], asyncio.run(aborted_round()))


async def failing_rounds():
    """Пять ботов без наград подряд — цикл гаснет сам, а не крутится вхолостую."""
    rounds, sent = [], []

    async def fake_start(shared, chat, nicks, ip, port, progress):
        rounds.append(list(nicks))
        shared["bots"].clear()
        shared["launch_task"] = asyncio.ensure_future(asyncio.sleep(0))
        return progress

    async def fake_collect(shared, launch_task, nicks, ip, port):
        return [{"nick": nick, "status": "error", "rewards": []} for nick in nicks], []

    async def fake_deliver(chat, accounts, report, *, note=None, totals=None):
        sent.append((totals["rounds"], list(report)))

    def next_nicks(ip, port, count):
        return [f"Ivan_Bad{len(rounds)}{number}" for number in range(1, count + 1)]

    shared = {"bots": {}, "stop_launch": False}
    with patch.object(main, "start_promo_batch", fake_start), \
            patch.object(main, "collect_promo_batch", fake_collect), \
            patch.object(main, "deliver_promo_report", fake_deliver), \
            patch.object(main, "promo_batch_nicks", next_nicks):
        await main.run_promo_unlimited(Chat(), shared, "80.66.82.19", 7030,
                                       ["Ivan_Bad01"], Progress(), pause_sec=0)
    return rounds, sent, shared


rounds, sent, shared = asyncio.run(failing_rounds())
check("no rewards.json is sent while nothing has been collected",
      len(rounds) == main.UNLIMITED_FAILED_ROUNDS and sent == [], (len(rounds), sent))
check("the loop gives up after the failed batches in a row",
      shared["stop_launch"] is False and shared["promo_loop"] is None, shared)


async def stop_waits_for_the_loop():
    """«⏹ Остановить всех» must not leave the unlimited loop running in the background."""
    state = {"exited": False}

    async def loop_task(shared):
        while not shared.get("stop_launch"):
            await asyncio.sleep(0.01)
        state["exited"] = True

    shared = {"stop_launch": False, "bots": {}}
    shared["promo_loop"] = asyncio.ensure_future(loop_task(shared))
    await asyncio.sleep(0)
    await main.cancel_launch(shared)
    return state["exited"]


check("«Остановить всех» waits for the unlimited loop to leave",
      asyncio.run(stop_waits_for_the_loop()) is True)


async def mixed_rounds():
    """В JSON попадают только те, кто реально забрал награду, и без дублей."""
    rounds, delivered = [], []

    async def fake_start(shared, chat, nicks, ip, port, progress):
        rounds.append(list(nicks))
        shared["bots"].clear()
        for index, nick in enumerate(nicks, 1):
            shared["bots"][index] = {"process": FakeProcess(nick), "status": pathlib.Path("s.json"),
                                     "nick": nick, "endpoint": f"{ip}:{port}", "mode": "auto",
                                     "password": main.PROMO_PASSWORD, "promo_batch": True,
                                     "promo_unlimited": True}
        shared["launch_task"] = asyncio.ensure_future(asyncio.sleep(0))
        return progress

    async def fake_collect(shared, launch_task, nicks, ip, port):
        accounts = []
        for index, nick in enumerate(nicks):
            failed = nick.endswith("_fail")
            accounts.append({"nick": nick,
                             "status": "error" if failed else "ok",
                             "rewards": [] if failed else [{"award_id": 12, "name": "Винтовка М-67"}]})
        report = main.promo_report_payload(shared, accounts, ip, port)
        if len(rounds) >= 2:
            shared["stop_launch"] = True
        return accounts, report

    async def fake_deliver(chat, accounts, report, *, note=None, totals=None):
        delivered.append({"nicks": [row["nick"] for row in report], "accounts": len(accounts),
                          "caption": main.promo_caption(list(accounts), note=note, totals=dict(totals))})

    def next_nicks(ip, port, count):
        index = len(rounds) + 1
        return [f"Ivan_Mix{index}{number}" for number in range(1, count + 1)] + ["Ivan_Mix_fail"]

    shared = {"bots": {}, "stop_launch": False}
    first = [f"Ivan_Mix0{n}" for n in range(1, main.promo_batch_limit() + 1)] + ["Ivan_Mix_fail"]
    with patch.object(main, "start_promo_batch", fake_start), \
            patch.object(main, "collect_promo_batch", fake_collect), \
            patch.object(main, "deliver_promo_report", fake_deliver), \
            patch.object(main, "promo_batch_nicks", next_nicks):
        await main.run_promo_unlimited(Chat(), shared, "80.66.82.19", 7030, first,
                                       Progress(), pause_sec=0)
    return rounds, delivered


rounds, delivered = asyncio.run(mixed_rounds())
check("an account without a reward never reaches rewards.json",
      all(not nick.endswith("_fail") for entry in delivered for nick in entry["nicks"]),
      [entry["nicks"] for entry in delivered])
winners, attempted = main.promo_batch_limit(), main.promo_batch_limit() + 1
check("rewards.json accumulates only the winners of every batch",
      [len(entry["nicks"]) for entry in delivered] == [winners, winners * 2],
      [len(entry["nicks"]) for entry in delivered])
check("the chat still counts every attempted account",
      f"Награда получена на {winners} из {attempted} аккаунтов." in delivered[0]["caption"]
      and f"Награда получена на {winners * 2} из {attempted * 2} аккаунтов." in delivered[1]["caption"],
      [entry["caption"].splitlines()[1] for entry in delivered])
check("the chat sums the winners of all batches",
      f"🔫 Выпало оружие — М-67 × {winners * 2}" in delivered[1]["caption"]
      and f"♾ За запуск · партий: 2 · новых аккаунтов: {attempted * 2} · с наградой: {winners * 2}"
      in delivered[1]["caption"], delivered[1]["caption"])
check("no nick is listed twice across batches",
      len({nick.casefold() for entry in delivered for nick in entry["nicks"]}) == winners * 2,
      [entry["nicks"] for entry in delivered])


# ---------- caption ----------
accounts = [{"nick": "Ivan_Almov", "status": "ok",
             "rewards": [{"award_id": 1, "name": "300 000 ₽ виртов"}, {"award_id": 12, "name": "Винтовка М-67"}]},
            {"nick": "Petr_Borlin", "status": "error", "rewards": []}]
totals = {"rounds": 3, "accounts": 15, "completed": 12}
caption = main.promo_caption(accounts, note="♾ Безлимит · партия #3", totals=totals)
check("caption keeps the promo summary", "Промокод" in caption and "1 из 2 аккаунтов" in caption, caption)
check("caption adds the unlimited note and the run totals",
      caption.startswith("♾ Безлимит · партия #3")
      and "♾ За запуск · партий: 3 · новых аккаунтов: 15 · с наградой: 12" in caption, caption)
check("caption sums the money and the weapon",
      "💰 Виртов по известным наградам — 300.000 ₽" in caption
      and "🔫 Выпало оружие — М-67 × 1" in caption, caption)
check("single-shot promo caption stays untouched",
      "♾" not in main.promo_caption(accounts), main.promo_caption(accounts))


# ---------- menu and wizard ----------
def callback_labels(markup):
    return {button.callback_data: button.text for row in markup.inline_keyboard for button in row}


buttons = callback_labels(main.menu())
check("menu has both promo buttons",
      buttons.get("promo") == "Промо-М67" and buttons.get("unlimited") == "♾ Безлимит", buttons)


async def wizard():
    chat = Chat()
    update = SimpleNamespace(effective_chat=chat, callback_query=None, effective_message=None)
    context = SimpleNamespace(user_data={}, bot_data={})
    await main.begin_mode(update, context, "unlimited")
    started = dict(context.user_data)
    check("«Безлимит» asks only for the server",
          started.get("mode") == "unlimited" and started.get("step") == "ip"
          and started.get("count") == main.promo_batch_limit()
          and "Введите публичный IP" in chat.sent[-1] and "Остановить всех" in chat.sent[-1],
          (started, chat.sent[-1]))

    launched = {}

    async def fake_launch(update, context):
        launched.update(dict(context.user_data))

    def rp_nick(ip, port, seen, *, first_name=None, busy=None):
        return f"Ivan_Pet{len(seen) + 1}ov"

    context.user_data.clear()
    context.user_data.update(mode="unlimited", step="port", ip="80.66.82.19", port=7030)
    with patch.object(main, "launch_accounts", fake_launch), \
            patch.object(main, "online_nicks", lambda ip, port, **kw: {"Ivan_Petrov"}), \
            patch.object(main.rakbot, "random_rp_nick", rp_nick):
        await main.advance_after_port(update, context)
    nicks = [nick for nick, _ in launched.get("accounts", [])]
    check("no count question: the batch is fixed at the promo limit and gets fresh RP nicks",
          launched.get("mode") == "unlimited" and launched.get("count") == main.promo_batch_limit()
          and nicks == ["Ivan_Pet1ov", "Ivan_Pet2ov", "Ivan_Pet3ov", "Ivan_Pet4ov", "Ivan_Pet5ov"][:len(nicks)]
          and len(nicks) == main.promo_batch_limit(), (nicks, launched.get("count")))

    context.user_data.clear()
    context.user_data.update(mode="promo", step="port", ip="80.66.82.19", port=7030)
    with patch.object(main, "launch_accounts", fake_launch):
        await main.advance_after_port(update, context)
    check("«Промо-М67» still asks for the account count",
          context.user_data.get("step") == "promo_count", context.user_data)


asyncio.run(wizard())


# ---------- launch entry point ----------
async def launch_paths():
    chat = Chat()
    update = SimpleNamespace(effective_chat=chat, callback_query=None, effective_message=None)
    bot_data = {"bots": {}}
    context = SimpleNamespace(user_data={}, bot_data=bot_data, application=None)
    pending = []

    def create_task(coro, **kwargs):
        task = asyncio.ensure_future(coro)
        pending.append(task)
        return task

    context.application = SimpleNamespace(create_task=create_task)
    batch = [(f"Ivan_Al{index}nov", None) for index in range(1, main.promo_batch_limit() + 1)]
    started = {}

    async def fake_loop(chat_, shared, ip, port, nicks, progress):
        started["nicks"] = list(nicks)

    direct = SimpleNamespace(is_direct_only_endpoint=lambda ip, port: True)
    with patch.object(main, "run_promo_unlimited", fake_loop), patch.object(main, "brversion", direct):
        context.user_data.update({"mode": "unlimited", "count": main.promo_batch_limit(),
                                  "ip": "80.66.82.19", "port": 7030, "accounts": list(batch)})
        await main.launch_accounts(update, context)
        await asyncio.gather(*pending)
    check("«Безлимит» hands the first batch to the loop instead of a single launch",
          started.get("nicks") == [nick for nick, _ in batch]
          and bot_data.get("promo_loop") is bot_data.get("promo_task")
          and bot_data.get("launch_task") is None, started)
    check("the start message says nothing more has to be typed",
          any("♾ Безлимит" in text and "rewards.json приходит после каждой партии" in text
              for text in chat.sent), chat.sent)

    single = {}
    launch_tasks = []

    async def fake_run_batch(*args, **kwargs):
        single["batch"] = kwargs

    async def fake_report(chat_, shared, launch_task, nicks, ip, port):
        single["report_nicks"] = list(nicks)

    def create_single_task(coro, **kwargs):
        task = asyncio.ensure_future(coro)
        launch_tasks.append(task)
        return task

    context.user_data.clear()
    context.bot_data.clear()
    context.bot_data["bots"] = {}
    context.user_data.update({"mode": "promo", "count": 2, "ip": "80.66.82.19", "port": 7030,
                              "accounts": batch[:2]})
    context.application = SimpleNamespace(create_task=create_single_task)
    with patch.object(main, "run_batch", fake_run_batch), patch.object(main, "send_promo_report", fake_report), \
            patch.object(main, "brversion", direct):
        await main.launch_accounts(update, context)
        await context.bot_data["launch_task"]
        await asyncio.gather(*launch_tasks)
    check("«Промо-М67» keeps sending exactly one rewards.json",
          single.get("report_nicks") == [nick for nick, _ in batch[:2]]
          and single.get("batch", {}).get("promo_batch") is True
          and "promo_loop" not in context.bot_data, single)


asyncio.run(launch_paths())


# ---------- start_promo_batch wiring ----------
async def batch_wiring():
    captured = {}

    async def fake_run_batch(shared, accounts, ip, port, mode, progress, tutorial, **kwargs):
        captured["accounts"] = list(accounts)
        captured["mode"] = mode
        captured["tutorial"] = tutorial
        captured["kwargs"] = kwargs
        await asyncio.sleep(0)

    root = pathlib.Path(tempfile.mkdtemp())
    shared = {"bots": {1: {"process": FakeProcess("old"), "status": pathlib.Path("s.json"),
                           "nick": "old", "endpoint": "x"}},
              "stop_launch": False, "batch": "stale"}
    progress = Progress()
    with patch.object(main, "run_batch", fake_run_batch), \
            patch.object(main.rakbot, "DATA", root), \
            patch.object(main, "online_nicks", lambda ip, port, **kw: set()):
        nicks = main.promo_batch_nicks("80.66.82.19", 7030, main.promo_batch_limit())
        await main.start_promo_batch(shared, Chat(), nicks, "80.66.82.19", 7030, progress)
        await shared["launch_task"]
    shutil.rmtree(root, ignore_errors=True)
    check("each unlimited batch uses fresh RP nicks",
          len(nicks) == main.promo_batch_limit() and len(set(nicks)) == len(nicks), nicks)
    check("a new batch replaces the finished one and reuses the progress message",
          shared["bots"] == {} and shared["batch"] != "stale"
          and shared["batch_total"] == main.promo_batch_limit() and progress.texts == [], shared)
    check("the batch runs the promo scenario, not the usual auto prologue",
          captured.get("accounts") == [(nick, main.PROMO_PASSWORD) for nick in nicks]
          and captured.get("mode") == "auto" and captured.get("tutorial") is False
          and captured.get("kwargs") == {"promo_batch": True, "unlimited": True}, captured)


asyncio.run(batch_wiring())


# ---------- join gap and one batch at a time ----------
check("clients join with a 15 second gap",
      main.BOT_LAUNCH_GAP_SEC == 15 and main.bot_launch_gap_sec() == 15, main.bot_launch_gap_sec())
check("the next unlimited batch waits the same gap", main.UNLIMITED_ROUND_PAUSE == 15.0,
      main.UNLIMITED_ROUND_PAUSE)
with patch.dict(os.environ, {"BOT_LAUNCH_GAP_SEC": "25"}):
    check("the gap can be changed with BOT_LAUNCH_GAP_SEC", main.bot_launch_gap_sec() == 25)
with patch.dict(os.environ, {"BOT_LAUNCH_GAP_SEC": "abc"}):
    check("a broken value falls back to 15 seconds", main.bot_launch_gap_sec() == 15)
with patch.dict(os.environ, {"BOT_LAUNCH_GAP_SEC": "99999"}):
    check("the gap is clamped to a sane range", main.bot_launch_gap_sec() == 600)
with patch.dict(os.environ, {"PROMO_ROUND_PAUSE_SEC": "4"}):
    check("the pause between batches can be set apart from the join gap",
          main.promo_round_pause_sec() == 4.0, main.promo_round_pause_sec())
with patch.dict(os.environ, {"PROMO_ROUND_PAUSE_SEC": "abc"}):
    check("a broken pause falls back to the join gap",
          main.promo_round_pause_sec() == float(main.BOT_LAUNCH_GAP_SEC),
          main.promo_round_pause_sec())

check("a promo batch never uses the 5-parallel wave",
      main.batch_launch_concurrency(*main.CBT2_PARALLEL_AUTO_ENDPOINT, "auto", batched=True) == 1,
      main.batch_launch_concurrency(*main.CBT2_PARALLEL_AUTO_ENDPOINT, "auto", batched=True))
check("the ordinary CBT2 auto queue keeps its 5 streams",
      main.batch_launch_concurrency(*main.CBT2_PARALLEL_AUTO_ENDPOINT, "auto") == 5)


class BatchProgress:
    """run_batch reads .text before the first edit and appends every published frame."""

    def __init__(self):
        self.text = "start"
        self.texts = []

    async def edit_text(self, text):
        self.text = text
        self.texts.append(text)


async def sequential_batch():
    """Five promo accounts on the parallel CBT2 endpoint: they must join one by one."""
    import pathlib as pl
    import time as clock
    root = pl.Path(tempfile.mkdtemp())
    joins = []

    class LiveProcess:
        state_snapshot = {"state": "authenticated", "in_world": True}

        def poll(self):
            return None

        def terminate(self):
            self.poll = lambda: 0

        def wait(self, timeout=None):
            return 0

    def fake_launch(ip, port, nick, mode, password, proxy, tutorial, **kwargs):
        joins.append((nick, clock.monotonic()))
        folder = root / f"bot{len(joins)}"
        folder.mkdir(parents=True, exist_ok=True)
        status = folder / "status.json"
        status.write_text("{}")
        (folder / "state.json").write_text('{\"state\": \"authenticated\", \"in_world\": true}')
        return LiveProcess(), status

    shared = {"bots": {}, "stop_launch": False, "batch": "b", "batch_pending_count": 0,
              "batch_connecting_count": 0, "batch_queue_settled": False, "batch_attempted": 0,
              "batch_total": 3, "auto_proxy_refreshes": 0}
    accounts = [(f"Ivan_Al{index}nov", main.PROMO_PASSWORD) for index in range(1, 4)]
    direct = SimpleNamespace(is_direct_only_endpoint=lambda ip, port: True)
    with patch.object(main.rakbot, "launch", fake_launch), \
            patch.object(main, "resource_snapshot", lambda shared: None), \
            patch.object(main, "proxy_enabled", lambda: False), \
            patch.object(main, "pick_proxy", lambda shared, exclude=(): {"address": None, "label": "своё IP"}), \
            patch.object(main, "stop_process", AsyncMock()), \
            patch.object(main, "brversion", direct), \
            patch.dict(os.environ, {"BOT_LAUNCH_GAP_SEC": "0.4"}):
        progress = BatchProgress()
        task = asyncio.ensure_future(main.run_batch(shared, accounts, "80.66.82.19", 7030, "auto",
                                                   progress, False, promo_batch=True, unlimited=True))
        # The queue stays open while the batch is alive, so stop it once all five joined.
        while len(joins) < len(accounts) and not task.done():
            await asyncio.sleep(0.05)
        shared["stop_launch"] = True
        await asyncio.wait_for(task, timeout=10)
    gaps = [round(second[1] - first[1], 2) for first, second in zip(joins, joins[1:])]
    shutil.rmtree(root, ignore_errors=True)
    return joins, gaps, shared, progress.texts


async def sequential_batch_all():
    joins, gaps, shared, frames = await sequential_batch()
    check("a batch of five joins the server strictly one by one",
          [nick for nick, _ in joins] == ["Ivan_Al1nov", "Ivan_Al2nov", "Ivan_Al3nov"], joins)
    check("every next bot waits the full gap before joining",
          gaps and all(gap >= 0.4 for gap in gaps), gaps)
    check("the promo queue ignores the parallel CBT2 wave",
          all(entry["promo_batch"] and entry["promo_unlimited"] for entry in shared["bots"].values())
          and shared["batch_queue_settled"] is True, dict(list(shared["bots"].items())[:1]))
    check("the queue announces the countdown to the next join",
          any("Следующий бот #2 через 1 сек." in frame for frame in frames),
          [frame for frame in frames if "Следующий бот" in frame][:2])
    return joins, gaps, shared, gaps


joins, gaps, shared, frames = asyncio.run(sequential_batch_all())
async def overlap_guard():
    """start_promo_batch must not let two batches overlap on the server."""
    calls = []

    class Busy:
        def poll(self):
            return None

        def terminate(self):
            calls.append("terminate")

        def wait(self, timeout=None):
            return 0

    async def fake_run_batch(*args, **kwargs):
        await asyncio.sleep(0)

    shared = {"bots": {1: {"process": Busy(), "status": pathlib.Path("s.json"), "nick": "old",
                           "endpoint": "x"}}, "stop_launch": False}
    with patch.object(main, "run_batch", fake_run_batch), \
            patch.object(main, "wait_batch_off", lambda shared, timeout=10.0: asyncio.sleep(0, result=True)):
        waited = []

        async def spy(shared_, timeout=10.0):
            waited.append(len(shared_["bots"]))
            return True

        with patch.object(main, "wait_batch_off", spy):
            await main.start_promo_batch(shared, Chat(), ["Ivan_Newnov"], "1.1.1.1", 7777, None)
        return waited

check("the next batch waits until the previous clients are gone",
      asyncio.run(overlap_guard()) == [1])


async def wait_off_timeout():
    class Alive:
        def poll(self):
            return None

    shared = {"bots": {1: {"process": Alive(), "status": pathlib.Path("s.json"), "nick": "n"}}}
    return await main.wait_batch_off(shared, timeout=0.2), await main.wait_batch_off({"bots": {}})

check("wait_batch_off stops waiting on time and passes on an empty batch",
      asyncio.run(wait_off_timeout()) == (False, True), asyncio.run(wait_off_timeout()))

# ---------- RP nicknames ----------
async def rp_batches():
    """Promo batches must pick random RP names that nobody has on the server."""
    import re
    root = pathlib.Path(tempfile.mkdtemp())
    with patch.object(main.rakbot, "DATA", root), \
            patch.object(main, "online_nicks", lambda ip, port, **kw: {"Ivan_Petrov", "Petr_Smirnov"}):
        nicks = main.promo_batch_nicks("80.66.82.19", 7030, main.promo_batch_limit())
        again = main.promo_batch_nicks("80.66.82.19", 7030, main.promo_batch_limit())

        chat = Chat()
        update = SimpleNamespace(effective_chat=chat, callback_query=None, effective_message=None)
        context = SimpleNamespace(user_data={"mode": "promo", "step": "port", "ip": "80.66.82.19",
                                             "port": 7030, "count": main.promo_batch_limit()},
                                  bot_data={})
        asked = {}

        async def fake_launch(update_, context_):
            asked.update(dict(context_.user_data))

        with patch.object(main, "launch_accounts", fake_launch):
            await main.advance_after_port(update, context)
        wizard = [nick for nick, _ in asked.get("accounts", [])]
        shutil.rmtree(root, ignore_errors=True)
    pattern = re.compile(r"[A-Z][a-z]+_[A-Z][a-z]+$")
    check("promo nicks are RP Name_Surname", all(pattern.fullmatch(nick) for nick in nicks + wizard),
          [nick for nick in nicks if not pattern.fullmatch(nick)][:3])
    check("promo nicks skip the players who are online",
          not ({"Ivan_Petrov", "Petr_Smirnov"} & set(nicks)), nicks)
    check("promo batch has no repeated nicknames",
          len(set(nicks)) == len(nicks) == main.promo_batch_limit(), nicks)
    check("every unlimited batch gets other RP nicks", set(nicks).isdisjoint(again), (nicks, again))
    check("the promo wizard hands RP nicks to the launch",
          len(wizard) == main.promo_batch_limit() and all(pattern.fullmatch(nick) for nick in wizard),
          wizard)


asyncio.run(rp_batches())


def promo_shared():
    return {"bots": {}, "stop_launch": False, "batch": "b", "batch_pending_count": 0,
            "batch_connecting_count": 0, "batch_queue_settled": False, "batch_attempted": 0,
            "batch_total": 1, "auto_proxy_refreshes": 0}


class TakeoverProcess:
    def poll(self):
        return None

    def terminate(self):
        self.poll = lambda: 0

    def wait(self, timeout=None):
        return 0


async def taken_nick_retries():
    """«Ник занят» on the server — the bot takes another free RP name instead of failing."""
    root = pathlib.Path(tempfile.mkdtemp())
    joins = []
    scripted = iter(["Leonid_Perevragin", "Sasha_Regehenov"])
    taken = {"ivan_petrov", "leonid_perevragin"}

    def fake_launch(ip, port, nick, mode, password, proxy, tutorial, **kwargs):
        joins.append(nick)
        folder = root / f"try{len(joins)}"
        folder.mkdir(parents=True, exist_ok=True)
        free = nick.casefold() not in taken
        (folder / "status.json").write_text("{}")
        (folder / "state.json").write_text(json.dumps(
            {"state": "authenticated" if free else "nickname_taken", "in_world": free}))
        return TakeoverProcess(), folder / "status.json"

    shared, progress = promo_shared(), BatchProgress()
    direct = SimpleNamespace(is_direct_only_endpoint=lambda ip, port: True)
    with patch.object(main.rakbot, "launch", fake_launch), \
            patch.object(main.rakbot, "random_rp_nick", lambda *a, **kw: next(scripted)), \
            patch.object(main, "online_nicks", lambda ip, port, **kw: set()), \
            patch.object(main, "resource_snapshot", lambda shared: None), \
            patch.object(main, "proxy_enabled", lambda: False), \
            patch.object(main, "stop_process", AsyncMock()), \
            patch.object(main, "brversion", direct), \
            patch.dict(os.environ, {"BOT_LAUNCH_GAP_SEC": "0"}):
        task = asyncio.ensure_future(main.run_batch(shared, [("Ivan_Petrov", main.PROMO_PASSWORD)],
                                                    "80.66.82.19", 7030, "auto", progress, False,
                                                    promo_batch=True, unlimited=True))
        while len(joins) < 3 and not task.done():
            await asyncio.sleep(0.02)
        # The queue stays open while the client is alive — close it like «Стоп» would.
        shared["stop_launch"] = True
        await asyncio.wait_for(task, timeout=30)
    entry = shared["bots"][1]
    frames = progress.texts
    shutil.rmtree(root, ignore_errors=True)
    return joins, entry, frames


joins, entry, frames = asyncio.run(taken_nick_retries())
check("a nickname taken on the server is retried with another RP name",
      joins == ["Ivan_Petrov", "Leonid_Perevragin", "Sasha_Regehenov"], joins)
check("the promo bot finally enters under the free nickname",
      entry["nick"] == "Sasha_Regehenov" and entry.get("entered") is True
      and entry.get("promo_original_nick") == "Ivan_Petrov",
      (entry["nick"], entry.get("entered"), entry.get("promo_original_nick")))
check("the chat explains that the nickname was taken on the server",
      any("занят на сервере" in frame for frame in frames), [f for f in frames if "занят" in f][:2])


async def taken_nick_limit():
    """Promo gets more attempts than the story quest before it admits defeat."""
    root = pathlib.Path(tempfile.mkdtemp())
    joins = []
    counter = iter(range(1, 10_000))

    def fake_launch(ip, port, nick, mode, password, proxy, tutorial, **kwargs):
        joins.append(nick)
        folder = root / f"try{len(joins)}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "status.json").write_text("{}")
        (folder / "state.json").write_text('{\"state\": \"nickname_taken\"}')
        return TakeoverProcess(), folder / "status.json"

    shared, progress = promo_shared(), BatchProgress()
    direct = SimpleNamespace(is_direct_only_endpoint=lambda ip, port: True)
    with patch.object(main.rakbot, "launch", fake_launch), \
            patch.object(main.rakbot, "random_rp_nick", lambda *a, **kw: f"Ivan_S{next(counter)}"), \
            patch.object(main, "online_nicks", lambda ip, port, **kw: set()), \
            patch.object(main, "resource_snapshot", lambda shared: None), \
            patch.object(main, "proxy_enabled", lambda: False), \
            patch.object(main, "stop_process", AsyncMock()), \
            patch.object(main, "brversion", direct), \
            patch.dict(os.environ, {"BOT_LAUNCH_GAP_SEC": "0"}):
        task = asyncio.ensure_future(main.run_batch(shared, [("Ivan_Petrov", main.PROMO_PASSWORD)],
                                                    "80.66.82.19", 7030, "auto", progress, False,
                                                    promo_batch=True, unlimited=True))
        while len(joins) <= main.PROMO_NICK_RETRY_LIMIT and not task.done():
            await asyncio.sleep(0.02)
        shared["stop_launch"] = True
        await asyncio.wait_for(task, timeout=30)
    shutil.rmtree(root, ignore_errors=True)
    return joins


joins = asyncio.run(taken_nick_limit())
check("promo keeps looking for a free nickname up to its own retry limit",
      len(joins) == main.PROMO_NICK_RETRY_LIMIT + 1 > main.STORY_NICK_RETRY_LIMIT + 1, len(joins))

summary()
