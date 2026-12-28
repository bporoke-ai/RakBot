"""«♾ Безлимит» — промо-М67 партиями по пять новых аккаунтов, пока не нажат «Стоп»."""
import asyncio
import pathlib
import sys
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
        accounts = [{"nick": nick, "status": "ok", "collected": True, "promo_batch": True,
                     "rewards": [{"award_id": 12, "name": "Винтовка М-67"}]} for nick in nicks]
        report = [{"nick": account["nick"], "server": f"{ip}:{port}", "password": main.PROMO_PASSWORD,
                   "rewards": [reward["name"] for reward in account["rewards"]]} for account in accounts]
        if len(rounds) >= stop_after:
            shared["stop_launch"] = True   # «⏹ Остановить всех» нажато во время партии
        return accounts, report

    async def fake_deliver(chat, accounts, report, *, note=None, totals=None):
        reports.append({"note": note, "totals": dict(totals), "report": report})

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
check("each report carries exactly its own five accounts",
      all(len(entry["report"]) == main.promo_batch_limit() for entry in reports),
      [len(entry["report"]) for entry in reports])
check("report is marked as an unlimited batch",
      [entry["note"] for entry in reports] == ["♾ Безлимит · партия #1 · 80.66.82.19:7030",
                                               "♾ Безлимит · партия #2 · 80.66.82.19:7030"],
      [entry["note"] for entry in reports])
check("cumulative totals grow with every batch",
      [(entry["totals"]["rounds"], entry["totals"]["accounts"], entry["totals"]["completed"])
       for entry in reports] == [(1, 5, 5), (2, 10, 10)], [entry["totals"] for entry in reports])
check("rewards accumulate across batches (М-67 × 5 per batch)",
      reports[-1]["totals"]["weapons"] == [("Старина", 0), ("М-67", 10), ("Лямбда-3", 0)]
      and reports[-1]["totals"]["virts"] == 0, reports[-1]["totals"])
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
        sent.append(totals["rounds"])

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
check("batches without rewards are reported while they are attempted",
      len(rounds) == main.UNLIMITED_FAILED_ROUNDS == len(sent), (len(rounds), sent))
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


# ---------- caption ----------
accounts = [{"nick": "Ivan_Almov", "status": "ok", "rewards": [{"award_id": 12, "name": "Винтовка М-67"}]},
            {"nick": "Petr_Borlin", "status": "error", "rewards": []}]
totals = {"rounds": 3, "accounts": 15, "completed": 12, "virts": 3_000_000,
          "weapons": [("Старина", 2), ("М-67", 4), ("Лямбда-3", 0)]}
caption = main.promo_caption(accounts, note="♾ Безлимит · партия #3", totals=totals)
check("caption keeps the promo summary", "Промокод" in caption and "1 из 2 аккаунтов" in caption, caption)
check("caption adds the unlimited note and the totals",
      caption.startswith("♾ Безлимит · партия #3")
      and "♾ Безлимит · партий: 3 · новых аккаунтов: 15 · наград получено: 12" in caption
      and "♾ Виртов за всё время — 3.000.000 ₽" in caption
      and "♾ Оружие за всё время — Старина × 2, М-67 × 4" in caption, caption)
check("single-shot promo caption stays untouched", "♾" not in main.promo_caption(accounts),
      main.promo_caption(accounts))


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

    launch = []

    def pick(ip, port, seen, *, first_name=None):
        nick = f"Ivan_Al{len(launch) + 1}nov"
        launch.append(nick)
        return nick

    context.user_data.clear()
    context.user_data.update(mode="unlimited", step="port", ip="80.66.82.19", port=7030)
    with patch.object(main, "launch_accounts", fake_launch), \
            patch.object(main.rakbot, "random_story_nick", pick):
        await main.advance_after_port(update, context)
    check("no count question: the batch is fixed at the promo limit and gets fresh nicks",
          launched.get("mode") == "unlimited" and launched.get("count") == main.promo_batch_limit()
          and [nick for nick, _ in launched.get("accounts", [])] == launch and launch,
          launched)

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

    def pick(ip, port, seen, *, first_name=None):
        return f"Ivan_Al{len(seen) + 1}nov"

    shared = {"bots": {1: {"process": FakeProcess("old"), "status": pathlib.Path("s.json"),
                           "nick": "old", "endpoint": "x"}},
              "stop_launch": False, "batch": "stale"}
    progress = Progress()
    with patch.object(main, "run_batch", fake_run_batch), \
            patch.object(main.rakbot, "random_story_nick", pick):
        nicks = main.promo_batch_nicks("80.66.82.19", 7030, main.promo_batch_limit())
        await main.start_promo_batch(shared, Chat(), nicks, "80.66.82.19", 7030, progress)
        await shared["launch_task"]
    check("each unlimited batch uses fresh story nicks",
          len(nicks) == main.promo_batch_limit() and len(set(nicks)) == len(nicks), nicks)
    check("a new batch replaces the finished one and reuses the progress message",
          shared["bots"] == {} and shared["batch"] != "stale"
          and shared["batch_total"] == main.promo_batch_limit() and progress.texts == [], shared)
    check("the batch runs the promo scenario, not the usual auto prologue",
          captured.get("accounts") == [(nick, main.PROMO_PASSWORD) for nick in nicks]
          and captured.get("mode") == "auto" and captured.get("tutorial") is False
          and captured.get("kwargs") == {"promo_batch": True, "unlimited": True}, captured)


asyncio.run(batch_wiring())

summary()
