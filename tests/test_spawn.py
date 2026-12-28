import asyncio, sys, time as _t, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from helpers import check, summary
import main

LAUNCHES = []
STOPPED = []
STATE = {}
STATUS = {}


class Dead:
    def poll(self): return 1


class Alive:
    def poll(self): return None
    def terminate(self): pass
    def kill(self): pass
    def wait(self, timeout=None): return 0


def entry(nick, process=None, mode="auto", account_ready=False, **extra):
    data = {"nick": nick, "endpoint": "127.0.0.1:7777", "mode": mode,
            "account_ready": account_ready,
            "process": Alive() if process is None else process,
            "status": pathlib.Path(f"/tmp/{nick}.json"), "spawn_next_try": 0}
    data.update(extra)
    return data


def fake_launch(*args):
    LAUNCHES.append(args)
    return Dead(), pathlib.Path("/tmp/x.json")


async def fake_stop(data):
    STOPPED.append(data.get("nick"))


main.rakbot.launch = fake_launch
main.stop_process = fake_stop
main.read_state = lambda e: STATE.get(e["nick"], "authenticated")
main.read_status = lambda e: STATUS.get(e["nick"], {})


# 2. бот, уже нашедший цель, пропускается
LAUNCHES.clear()
done = entry("Done_Bot")
done["spawn_ok_target"] = "Арзамас"
shared = {"bots": {"1": done}, "spawn_target": "Арзамас"}
asyncio.run(main.spawn_tick(shared))
check("already spawned skipped", not LAUNCHES and done.get("spawn_ok_target") == "Арзамас", LAUNCHES)

# 3. спавн на целевом вокзале — цель достигнута, без перезахода
LAUNCHES.clear()
STATE["Hit_Bot"] = "authenticated"
STATUS["Hit_Bot"] = {"character": {"position": [843.65, 794.79, 12.47]}}
hit = entry("Hit_Bot")
shared = {"bots": {"1": hit}, "spawn_target": "Арзамас"}
asyncio.run(main.spawn_tick(shared))
check("station hit sets spawn_ok", hit.get("spawn_ok_target") == "Арзамас"
      and not LAUNCHES and "На спавне" in hit.get("spawn_note", ""), (hit, LAUNCHES))

# 4. позиция из details.position тоже читается
LAUNCHES.clear()
STATE["Pos_Bot"] = "submitted"
STATUS["Pos_Bot"] = {"position": [1807.63, 2517.39, 13.79]}
pos = entry("Pos_Bot")
shared = {"bots": {"1": pos}, "spawn_target": "Батырево"}
asyncio.run(main.spawn_tick(shared))
check("details position used", pos.get("spawn_ok_target") == "Батырево" and not LAUNCHES, (pos, LAUNCHES))

# 5. чужой вокзал — перезаход
LAUNCHES.clear()
STATE["Wrong_Bot"] = "authenticated"
STATUS["Wrong_Bot"] = {"character": {"position": [843.65, 794.79, 12.47]}}
shared = {"bots": {"1": entry("Wrong_Bot")}, "spawn_target": "Лыткарино"}
asyncio.run(main.spawn_tick(shared))
check("wrong station relogs", len(LAUNCHES) == 1 and LAUNCHES[0][2] == "Wrong_Bot", LAUNCHES)

# 6. застрявший вход (> 90 с) перекатывается
LAUNCHES.clear()
stuck = entry("Stuck_Bot")
stuck["spawn_wait_since"] = _t.monotonic() - 100
STATE["Stuck_Bot"] = "connecting"
shared = {"bots": {"1": stuck}, "spawn_target": "Арзамас"}
asyncio.run(main.spawn_tick(shared))
check("stuck bot relogged", len(LAUNCHES) == 1 and LAUNCHES[0][2] == "Stuck_Bot", LAUNCHES)

# 7. свежий вход не перезапускается, в заметке видно ожидание
LAUNCHES.clear()
STATE["Wait_Bot"] = "connecting"
waiter = entry("Wait_Bot")
shared = {"bots": {"1": waiter}, "spawn_target": "Арзамас"}
asyncio.run(main.spawn_tick(shared))
check("fresh waiter not relogged", not LAUNCHES and "заходит в игру" in waiter.get("spawn_note", ""),
      (LAUNCHES, waiter.get("spawn_note")))

# 8. координаты-кортеж тоже распознаются
LAUNCHES.clear()
STATUS["Tup_Bot"] = {"character": {"position": (843.65, 794.79, 12.47)}}
shared = {"bots": {"1": entry("Tup_Bot")}, "spawn_target": "Лыткарино"}
asyncio.run(main.spawn_tick(shared))
check("tuple coords trigger relog", len(LAUNCHES) == 1, LAUNCHES)

# 9. «Ник занят»: первый осмотр — ждём, не долбим перезапусками
LAUNCHES.clear()
busy = entry("Busy_Bot", process=Dead(), mode="auto", account_ready=True)
STATE["Busy_Bot"] = "nickname_taken"
shared = {"bots": {"1": busy}, "spawn_target": "Арзамас"}
asyncio.run(main.spawn_tick(shared))
check("nick busy waits first", not LAUNCHES and "ник уже занят" in busy.get("spawn_note", ""),
      (LAUNCHES, busy.get("spawn_note")))

# 10. после ожидания перезапуск идёт как ЛОГИН (existing)
busy["nick_busy_since"] = _t.monotonic() - 80
asyncio.run(main.spawn_tick(shared))
check("nick busy relaunches as login", len(LAUNCHES) == 1 and LAUNCHES[0][3] == "existing", LAUNCHES)

# 11. «нужна регистрация» — тоже ждёт
LAUNCHES.clear()
reg = entry("Reg_Bot", process=Dead(), mode="auto", account_ready=True)
STATE["Reg_Bot"] = "registration_required"
shared = {"bots": {"1": reg}, "spawn_target": "Арзамас"}
asyncio.run(main.spawn_tick(shared))
check("registration waits first", not LAUNCHES and "требует регистрацию" in reg.get("spawn_note", ""),
      (LAUNCHES, reg.get("spawn_note")))

# 12–13. отклонённые сессии останавливают поиск спавна
for state_name in ("connection_rejected", "kicked"):
    LAUNCHES.clear()
    rej = entry(f"Rej_{state_name}", process=Dead())
    STATE[f"Rej_{state_name}"] = state_name
    shared = {"bots": {"1": rej}, "spawn_target": "Арзамас"}
    asyncio.run(main.spawn_tick(shared))
    check(f"{state_name} stops search", not LAUNCHES and "остановлен" in rej.get("spawn_note", ""),
          (LAUNCHES, rej.get("spawn_note")))

# 14. незарегистрированный auto перезапускается как auto
LAUNCHES.clear()
STATE["Fresh_Bot"] = "authenticated"
STATUS["Fresh_Bot"] = {"position": [843.65, 794.79, 12.47]}
fresh = entry("Fresh_Bot", mode="auto", password=None, account_ready=False)
shared = {"bots": {"1": fresh}, "spawn_target": "Лыткарино"}
asyncio.run(main.spawn_tick(shared))
check("unready auto keeps auto mode", len(LAUNCHES) == 1 and LAUNCHES[0][3] == "auto", LAUNCHES)

# 15. зарегистрированный auto при перезаходе заходит логином (existing)
LAUNCHES.clear()
STATE["Ready_Bot"] = "authenticated"
STATUS["Ready_Bot"] = {"position": [843.65, 794.79, 12.47]}
ready = entry("Ready_Bot", mode="auto", password="pw", account_ready=True)
shared = {"bots": {"1": ready}, "spawn_target": "Лыткарино"}
asyncio.run(main.spawn_tick(shared))
check("ready auto relogs as existing", len(LAUNCHES) == 1 and LAUNCHES[0][3] == "existing", LAUNCHES)

summary()
