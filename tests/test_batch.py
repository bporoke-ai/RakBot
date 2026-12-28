import asyncio, json, sys, tempfile, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from helpers import check, summary
import main

LAUNCHES = []
PROCS = []
SCRIPT = []   # шаги fake_launch: {"state", "alive", "before"}


class FakeProcess:
    def __init__(self, alive):
        self.alive = alive
    def poll(self):
        return None if self.alive else 1


class Progress:
    text = "start"
    async def edit_text(self, text):
        self.text = text


def fake_launch(ip, port, nick, mode, password, proxy, tutorial):
    step = SCRIPT.pop(0)
    if step.get("before"):
        step["before"]()
    LAUNCHES.append((nick, mode, password))
    folder = ROOT / f"bot{len(LAUNCHES)}"
    folder.mkdir(parents=True, exist_ok=True)
    status = folder / "status.json"
    status.write_text("{}", encoding="utf-8")
    (folder / "state.json").write_text(
        json.dumps({"state": step.get("state", "connecting")}, separators=(",", ":")),
        encoding="utf-8")
    process = FakeProcess(bool(step.get("alive", False)))
    PROCS.append(process)
    return process, status


async def fake_stop(data):
    return


def state_file(n):
    return ROOT / f"bot{n}" / "state.json"


ROOT = pathlib.Path(tempfile.mkdtemp())
_ORIG_RAKBOT_LAUNCH = main.rakbot.launch
_ORIG_STOP_PROCESS = main.stop_process
_ORIG_RESOURCE_SNAPSHOT = main.resource_snapshot
_ORIG_PROXY_ENABLED = main.proxy_enabled
_ORIG_PICK_PROXY = main.pick_proxy
main.rakbot.launch = fake_launch
main.stop_process = fake_stop
main.resource_snapshot = lambda shared: None
main.proxy_enabled = lambda: False
main.pick_proxy = lambda shared, exclude=(): {"address": None, "label": "своё IP"}


def run(accounts, mode="auto"):
    LAUNCHES.clear()
    PROCS.clear()
    shared = {"bots": {}, "stop_launch": False}
    progress = Progress()
    asyncio.run(main.run_batch(shared, list(accounts), "1.2.3.4", 5555, mode, progress))
    return shared, progress


# 1. вылетевший вошедший аккаунт возвращается в конец очереди ТЕМ ЖЕ аккаунтом (логином)
def kill_first():
    PROCS[0].alive = False
    state_file(1).write_text(json.dumps({"state": "disconnected"}), encoding="utf-8")


SCRIPT[:] = [
    {"state": "authenticated", "alive": True},
    {"state": "disconnected", "alive": False, "before": kill_first},
    {"state": "disconnected", "alive": False},
]
shared, progress = run([("Aaa_Aaa", "p1"), ("Bbb_Bbb", "p2")])
check("entered drop requeues same account",
      [(n, m) for n, m, _ in LAUNCHES] == [("Aaa_Aaa", "auto"), ("Bbb_Bbb", "auto"), ("Aaa_Aaa", "existing")],
      LAUNCHES)
check("requeued keeps password", len(LAUNCHES) == 3 and LAUNCHES[2][2] == "p1", LAUNCHES)

# 2. «сервер на загрузке» — повторяем попытку тем же аккаунтом
SCRIPT[:] = [
    {"state": "server_loading", "alive": False},
    {"state": "disconnected", "alive": False},
]
shared, progress = run([("Ccc_Ccc", "p3")])
check("server_loading requeues",
      [(n, m) for n, m, _ in LAUNCHES] == [("Ccc_Ccc", "auto"), ("Ccc_Ccc", "existing")], LAUNCHES)

# 3. отклонённая сессия (connection_rejected) не крутится по кругу
SCRIPT[:] = [{"state": "connection_rejected", "alive": False}]
shared, progress = run([("Ddd_Ddd", "p4")])
check("rejected does not requeue", len(LAUNCHES) == 1, LAUNCHES)

# 4. «Ник уже занят» без входа — тоже не крутится (спавн-путь решает это своей паузой)
SCRIPT[:] = [{"state": "nickname_taken", "alive": False}]
shared, progress = run([("Eee_Eee", "p5")])
check("nickname_taken does not loop in batch", len(LAUNCHES) == 1, LAUNCHES)

# 5. очередь завершается, когда все мертвы
check("queue finishes", "Очередь запуска завершена" in progress.text, progress.text)

# 6. 5 потоков строго ТОЛЬКО для CBT2 80.66.82.19:7030 и строго ТОЛЬКО в режиме «Авто»
check("concurrency=5 strictly on 80.66.82.19:7030 auto",
      main.batch_launch_concurrency("80.66.82.19", 7030, "auto") == 5)
check("concurrency=1 on 80.66.82.19:7030 existing",
      main.batch_launch_concurrency("80.66.82.19", 7030, "existing") == 1)
check("concurrency=1 on other CBT server auto",
      main.batch_launch_concurrency("80.66.82.55", 5300, "auto") == 1)
check("concurrency=1 on prod server auto",
      main.batch_launch_concurrency("80.66.82.192", 5125, "auto") == 1)


def _test_parallel_5_streams_and_broadcast_gate():
    import threading
    import time as _time

    lock = threading.Lock()
    active_handshakes = 0
    max_concurrent = 0
    launched_records = []
    stream_procs = []

    def parallel_fake_launch(ip, port, nick, mode, password, proxy, tutorial):
        nonlocal active_handshakes, max_concurrent
        with lock:
            idx = len(launched_records) + 1
            launched_records.append((ip, int(port), nick, mode, proxy))
            active_handshakes += 1
            if active_handshakes > max_concurrent:
                max_concurrent = active_handshakes
        folder = ROOT / f"pstream_{idx}"
        folder.mkdir(parents=True, exist_ok=True)
        status = folder / "status.json"
        status.write_text("{}", encoding="utf-8")
        state_path = folder / "state.json"
        state_path.write_text(
            json.dumps({"state": "connecting", "in_world": False, "cbt2_autotext_ready": False}),
            encoding="utf-8",
        )
        proc = FakeProcess(True)
        with lock:
            stream_procs.append((proc, state_path))

        def _complete_auth_later():
            nonlocal active_handshakes
            _time.sleep(0.18)
            with lock:
                active_handshakes -= 1
            state_path.write_text(
                json.dumps({"state": "authenticated", "in_world": False, "cbt2_autotext_ready": False}),
                encoding="utf-8",
            )
            # Let worker finish naturally right after auth so run_batch exits cleanly
            _time.sleep(0.22)
            proc.alive = False

        threading.Thread(target=_complete_auth_later, daemon=True).start()
        return proc, status

    prev_launch = main.rakbot.launch
    main.rakbot.launch = parallel_fake_launch
    try:
        twelve_accounts = [(f"Bot{i}_Stream", f"pw{i}") for i in range(1, 13)]
        shared_p = {"bots": {}, "stop_launch": False, "batch_total": 12, "batch_attempted": 0}
        prog_p = Progress()
        t0 = _time.monotonic()
        asyncio.run(main.run_batch(shared_p, list(twelve_accounts), "80.66.82.19", 7030, "auto", prog_p))
        elapsed = _time.monotonic() - t0
        check("5 streams launched all 12 accounts", len(launched_records) == 12, len(launched_records))
        check("peak simultaneous streams == 5", max_concurrent == 5, max_concurrent)
        check(
            "waves of 5 enforce >=2s inter-wave cooldown while beating 33s sequential",
            4.0 <= elapsed < 9.5,
            round(elapsed, 2),
        )
        check("all 5-stream CBT2 launches bypassed proxy",
              all(rec[4] is None and rec[3] == "auto" for rec in launched_records), launched_records)

        # Verify 80.66.82.19:7030 in `existing` mode stays strictly single-stream (peak == 1)
        launched_records.clear()
        max_concurrent = 0
        shared_seq = {"bots": {}, "stop_launch": False, "batch_total": 2, "batch_attempted": 0}
        asyncio.run(
            main.run_batch(
                shared_seq,
                [("SeqOne_Bot", "p1"), ("SeqTwo_Bot", "p2")],
                "80.66.82.19",
                7030,
                "existing",
                Progress(),
            )
        )
        check("existing mode on 80.66.82.19:7030 stays 1 stream", max_concurrent == 1, max_concurrent)
    finally:
        main.rakbot.launch = prev_launch


_test_parallel_5_streams_and_broadcast_gate()


def _test_broadcast_waits_for_all_accounts_entered():
    import threading

    async def _scenario():
        b_lock = threading.Lock()
        b_procs = []
        b_states = {}
        b_controls = {}

        def b_launch(ip, port, nick, mode, password, proxy, tutorial):
            with b_lock:
                idx = len(b_procs) + 1
                proc = FakeProcess(True)
                b_procs.append(proc)
            folder = ROOT / f"bcast_{idx}_{nick}"
            folder.mkdir(parents=True, exist_ok=True)
            status = folder / "status.json"
            status.write_text("{}", encoding="utf-8")
            st_path = folder / "state.json"
            # Bots 1..5 immediately enter world & finish setup; Bot 6 (`Cast6_Acc`) is authenticated but NOT in world yet!
            in_world_now = nick != "Cast6_Acc"
            st_path.write_text(
                json.dumps(
                    {
                        "state": "authenticated",
                        "in_world": in_world_now,
                        "cbt2_autotext_ready": in_world_now,
                    }
                ),
                encoding="utf-8",
            )
            with b_lock:
                b_states[nick] = st_path
                b_controls[nick] = folder / "control_request.json"
            return proc, status

        prev_launch = main.rakbot.launch
        main.rakbot.launch = b_launch
        try:
            accs = [(f"Cast{i}_Acc", f"pw{i}") for i in range(1, 7)]
            shared_b = {
                "bots": {},
                "stop_launch": False,
                "batch_total": 6,
                "batch_attempted": 0,
                "batch_pending_count": 6,
                "batch_connecting_count": 0,
                "batch_queue_settled": False,
            }
            shared_b["launch_task"] = asyncio.create_task(
                main.run_batch(shared_b, list(accs), "80.66.82.19", 7030, "auto", Progress())
            )
            msg_task = asyncio.create_task(main.periodic_auto_messages(shared_b, ["Тест рассылки"], 0.05))

            # Wait until all 6 accounts are authenticated (`batch_queue_settled == True`), while Bot #6 is still NOT in world
            deadline = asyncio.get_running_loop().time() + 3.0
            while asyncio.get_running_loop().time() < deadline and not shared_b.get("batch_queue_settled"):
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.25)

            any_early = any(ctrl.exists() for ctrl in b_controls.values())
            check("broadcast blocked while 6th account not in game yet",
                  len(b_controls) == 6 and shared_b.get("batch_queue_settled") is True and not any_early,
                  {k: c.exists() for k, c in b_controls.items()})

            # Now Bot #6 enters world, but CBT2 auto-upgrade is still running (`cbt2_autotext_ready: False`)
            b_states["Cast6_Acc"].write_text(
                json.dumps({"state": "authenticated", "in_world": True, "cbt2_autotext_ready": False}),
                encoding="utf-8",
            )
            for ent in shared_b["bots"].values():
                ent.pop("state_cache", None)
            await asyncio.sleep(0.2)
            check("broadcast still blocked while 6th account in CBT2 setup",
                  not any(ctrl.exists() for ctrl in b_controls.values()),
                  {k: c.exists() for k, c in b_controls.items()})

            # Now Bot #6 finishes entering the game (`in_world: True, cbt2_autotext_ready: True`) ->
            # bots write one by one with a 1-second delay between each bot (not all 6 simultaneously!)
            b_states["Cast6_Acc"].write_text(
                json.dumps({"state": "authenticated", "in_world": True, "cbt2_autotext_ready": True}),
                encoding="utf-8",
            )
            for ent in shared_b["bots"].values():
                ent.pop("state_cache", None)

            await asyncio.sleep(0.35)
            early_ready_cnt = sum(1 for ctrl in b_controls.values() if ctrl.exists())
            check(
                "autotext/VIP sends sequentially (not all 6 simultaneously at t=0)",
                1 <= early_ready_cnt <= 2,
                early_ready_cnt,
            )

            deadline = asyncio.get_running_loop().time() + 7.5
            while asyncio.get_running_loop().time() < deadline and not all(ctrl.exists() for ctrl in b_controls.values()):
                await asyncio.sleep(0.05)

            check("broadcast starts across ALL 6 accounts once all entered game",
                  len(b_controls) == 6 and all(ctrl.exists() for ctrl in b_controls.values()),
                  {k: c.exists() for k, c in b_controls.items()})

            send_stamps = sorted(
                json.loads(ctrl.read_text(encoding="utf-8"))["time"]
                for ctrl in b_controls.values()
                if ctrl.exists()
            )
            gaps = [round(b - a, 3) for a, b in zip(send_stamps, send_stamps[1:])]
            check(
                "each bot writes >=1.0s after the previous bot",
                len(gaps) == 5 and all(g >= 0.95 for g in gaps),
                gaps,
            )

            # Clean shutdown
            shared_b["stop_launch"] = True
            for proc in b_procs:
                proc.alive = False
            await shared_b["launch_task"]
            await asyncio.wait_for(msg_task, timeout=2.0)
        finally:
            main.rakbot.launch = prev_launch

    asyncio.run(_scenario())


_test_broadcast_waits_for_all_accounts_entered()


def _test_auto_upgrade_settings_toggle():
    prev_data = main.rakbot.DATA
    temp_data = ROOT / "settings_data"
    temp_data.mkdir(parents=True, exist_ok=True)
    main.rakbot.DATA = temp_data
    screens = []

    async def fake_show_screen(_update, text, reply_markup=None):
        screens.append((text, reply_markup))

    prev_show_screen = main.show_screen
    main.show_screen = fake_show_screen
    try:
        class _Ctx:
            user_data = {}
            bot_data = {}

        check("auto_upgrade default ON",
              main.auto_upgrade_enabled() is True and main.rakbot.read_auto_upgrade_setting() is True)
        asyncio.run(main.show_settings(None, _Ctx()))
        check("settings shows Автопрокачка ВКЛ",
              "Автопрокачка (ЗБТ): включена" in screens[-1][0], screens[-1][0])

        asyncio.run(main.show_settings(None, _Ctx(), auto_upgrade_toggle=True))
        check("auto_upgrade toggled OFF",
              main.auto_upgrade_enabled() is False and main.rakbot.read_auto_upgrade_setting() is False)
        check("settings shows Автопрокачка ВЫКЛ",
              "Автопрокачка (ЗБТ): выключена" in screens[-1][0], screens[-1][0])

        asyncio.run(main.show_settings(None, _Ctx(), auto_upgrade_toggle=True))
        check("auto_upgrade toggled back ON",
              main.auto_upgrade_enabled() is True and main.rakbot.read_auto_upgrade_setting() is True)
    finally:
        main.show_screen = prev_show_screen
        main.rakbot.DATA = prev_data


_test_auto_upgrade_settings_toggle()


def _test_unified_tests_menu_and_cbt2_upgrade_test():
    screens = []
    sent_docs = []
    prev_show_screen = main.show_screen
    prev_launch = main.rakbot.launch
    prev_budget = main.memory_budget

    async def fake_show_screen(_update, text, reply_markup=None, parse_mode=None):
        screens.append((text, reply_markup))

    class _FakeChat:
        type = "private"

        async def send_message(self, text):
            p = Progress()
            p.text = text
            return p

        async def send_document(self, document, filename, caption=""):
            sent_docs.append((filename, caption, json.loads(document.getvalue().decode("utf-8"))))

    class _Ctx:
        def __init__(self):
            self.user_data = {}
            self.bot_data = {"bots": {}, "batch": "tbatch"}
            self.args = []

    main.show_screen = fake_show_screen
    main.memory_budget = lambda: None
    try:
        # 1. Main menu has section:tests, and section:tests has both Uncle Slava & CBT2 auto-upgrade tests
        menu_markup = main.menu()
        menu_callbacks = [btn.callback_data for row in menu_markup.inline_keyboard for btn in row]
        check("main menu has section:tests", "section:tests" in menu_callbacks, menu_callbacks)

        ctx = _Ctx()
        asyncio.run(main.show_section(None, ctx, "tests"))
        tests_text, tests_markup = screens[-1]
        tests_callbacks = [btn.callback_data for row in tests_markup.inline_keyboard for btn in row]
        check("section:tests unites Slava and CBT2 upgrade tests",
              "test:slava" in tests_callbacks and "test:cbt2_upgrade" in tests_callbacks,
              tests_callbacks)
        check("section:tests describes both tests",
              "Дяди Славы" in tests_text and "автопрокачки CBT2" in tests_text,
              tests_text)

        # 2. Opening test:cbt2_upgrade shows 80.66.82.19:7030 default + custom option
        asyncio.run(main.begin_cbt2_upgrade_test(None, ctx))
        cbt_prompt_text, cbt_prompt_markup = screens[-1]
        cbt_prompt_callbacks = [btn.callback_data for row in cbt_prompt_markup.inline_keyboard for btn in row]
        check("cbt2_upgrade menu offers default 80.66.82.19:7030 and custom endpoint",
              "test:cbt2_upgrade:default" in cbt_prompt_callbacks
              and "test:cbt2_upgrade:custom" in cbt_prompt_callbacks,
              cbt_prompt_callbacks)

        # 3. Run CBT2 upgrade test simulating a failure at case_unlock -> pinpoints exact stage & sends JSON report
        def fake_cbt2_fail_launch(ip, port, nick, mode, password, proxy, tutorial, *, auto_upgrade=None):
            check("cbt2 test forces auto_upgrade=True and no proxy",
                  auto_upgrade is True and proxy is None and mode == "auto",
                  (auto_upgrade, proxy, mode))
            folder = ROOT / "cbt2_diag_fail"
            folder.mkdir(parents=True, exist_ok=True)
            status_path = folder / "status.json"
            proc = FakeProcess(True)
            proc.terminate = lambda: setattr(proc, "alive", False)
            proc.wait = lambda timeout=None: 0
            proc.status_snapshot = {
                "state": "authenticated",
                "in_world": True,
                "cbt2_autotext_ready": True,
                "events": ["CBT2: открываем /donate -> «Кейсы»"],
                "engine_log": ["[12:00:00] INIT"],
                "interface_events": [],
                "cbt2_setup": {
                    "enabled": True,
                    "state": "partial",
                    "stage_label": "Автопрокачка завершена частично / остановлена на сбое",
                    "vip_purchased": True,
                    "vip_claimed": True,
                    "level": 1,
                    "target_level": 3,
                    "cases_opened": 0,
                    "exp_claimed_count": 0,
                    "exp_claimed_points": 0,
                    "failed_stage": "case_unlock",
                    "failed_stage_label": "Переход из /donate (127) в меню «Кейсы» (73)",
                    "failed_reason": "меню «Кейсы» (73) не открылось из /donate (127)",
                    "failed_at_utc": "18:25:00 UTC",
                    "last_sent": 'id=127 {"cmd":3}',
                    "last_received": 'id=127 {"o":1}',
                    "trace": [
                        "[18:24:50] (+  1.2s) [vip_claim_reward] OK: VIP Silver 365д активирован",
                        "[18:24:55] (+  6.2s) [case_unlock] PROBE: кандидат 1/30 для «Кейсы»: {\"cmd\":3}",
                        "[18:25:00] (+ 11.2s) [case_unlock] FAIL: Этап «Переход из /donate (127) в меню «Кейсы» (73)»",
                    ],
                    "summary": "⚠️ VIP Silver 365д активен • Уровень 1/3 (кейсов: 0)",
                },
            }
            proc.state_snapshot = {"state": "authenticated", "in_world": True, "cbt2_autotext_ready": True}
            status_path.write_text("{}", encoding="utf-8")
            return proc, status_path

        main.rakbot.launch = fake_cbt2_fail_launch
        chat = _FakeChat()
        prog = Progress()
        shared_test = {"bots": {}, "batch": "cbt2test", "stop_launch": False}
        asyncio.run(
            main.run_cbt2_upgrade_test(
                shared_test, chat, "80.66.82.19", 7030, "Diag_Bot", "pw123", prog
            )
        )
        check("live progress pinpoints exact failure stage",
              "Переход из /donate (127) в меню «Кейсы» (73)" in prog.text
              and "PROBE: кандидат 1/30" in prog.text,
              prog.text)
        check("cbt2_upgrade_test.json report uploaded with trace and failed_stage",
              len(sent_docs) == 1
              and sent_docs[0][0] == "cbt2_upgrade_test.json"
              and sent_docs[0][2]["result"] == "partial:case_unlock"
              and sent_docs[0][2]["failed_stage"] == "case_unlock"
              and len(sent_docs[0][2]["cbt2_setup"]["trace"]) == 3,
              sent_docs)

        # 4. Verify format_status & bot_keyboard include failure stage and cbt2_logs button
        bot_entry = shared_test["bots"][1]
        status_card = main.format_status(1, bot_entry)
        check("format_status shows exact stage where auto-upgrade failed",
              "❌ На каком моменте упал: Переход из /donate (127) в меню «Кейсы» (73)" in status_card,
              status_card)
        ctx_kb = _Ctx()
        ctx_kb.bot_data = shared_test
        kb = main.bot_keyboard(ctx_kb, 1, bot_entry)
        kb_callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        check("bot_keyboard exposes cbt2_logs button on CBT2 bots",
              "b:cbt2test:1:cbt2_logs" in kb_callbacks,
              kb_callbacks)
    finally:
        main.show_screen = prev_show_screen
        main.rakbot.launch = prev_launch
        main.memory_budget = prev_budget


_test_unified_tests_menu_and_cbt2_upgrade_test()


def _test_wave_waits_100pct_in_world_and_retries_transient_drops():
    import threading
    import time as _time

    w_lock = threading.Lock()
    launch_times = {}
    world_ready_times = {}
    attempts_by_nick = {}
    summary_during_retry = []
    all_procs = []

    def wave_launch(ip, port, nick, mode, password, proxy, tutorial):
        with w_lock:
            attempt = attempts_by_nick.get(nick, 0) + 1
            attempts_by_nick[nick] = attempt
            launch_times.setdefault(nick, []).append(_time.monotonic())
            idx = sum(attempts_by_nick.values())
        folder = ROOT / f"wave_gate_{idx}_{nick}_{attempt}"
        folder.mkdir(parents=True, exist_ok=True)
        status = folder / "status.json"
        status.write_text("{}", encoding="utf-8")
        st_path = folder / "state.json"

        # Bot #3 suffers a transient handshake_timeout on attempt #1, then succeeds on attempt #2
        if nick == "Wave3_Bot" and attempt == 1:
            st_path.write_text(
                json.dumps({"state": "handshake_timeout", "in_world": False, "cbt2_autotext_ready": False}),
                encoding="utf-8",
            )
            proc = FakeProcess(False)
            with w_lock:
                all_procs.append(proc)
            return proc, status

        st_path.write_text(
            json.dumps({"state": "authenticated", "in_world": False, "cbt2_autotext_ready": False}),
            encoding="utf-8",
        )
        proc = FakeProcess(True)
        with w_lock:
            all_procs.append(proc)

        def _enter_world_delayed():
            # Bot #5 takes 0.55s after auth to enter 100% in_world=True
            delay = 0.55 if nick == "Wave5_Bot" else 0.08
            _time.sleep(delay)
            st_path.write_text(
                json.dumps({"state": "authenticated", "in_world": True, "cbt2_autotext_ready": True}),
                encoding="utf-8",
            )
            with w_lock:
                world_ready_times[nick] = _time.monotonic()

        threading.Thread(target=_enter_world_delayed, daemon=True).start()
        return proc, status

    async def _run_wave_scenario():
        accs = [(f"Wave{i}_Bot", f"pw{i}") for i in range(1, 7)]
        shared_w = {
            "bots": {},
            "stop_launch": False,
            "batch_total": 6,
            "batch_attempted": 0,
            "follow_target": "Target_Leader",
            "repeat_target": "Target_Leader",
        }
        prog_w = Progress()

        class _RecordingProgress:
            text = "start"
            async def edit_text(self, txt):
                self.text = txt
                if not shared_w.get("stop_launch"):
                    summary_during_retry.append(txt)

        rec_prog = _RecordingProgress()
        task = asyncio.create_task(
            main.run_batch(shared_w, list(accs), "80.66.82.19", 7030, "auto", rec_prog)
        )
        deadline = asyncio.get_running_loop().time() + 14.0
        while asyncio.get_running_loop().time() < deadline and not shared_w.get("batch_queue_settled"):
            await asyncio.sleep(0.05)

        shared_w["stop_launch"] = True
        for p in all_procs:
            p.alive = False
        await task
        return shared_w, rec_prog

    prev_launch = main.rakbot.launch
    main.rakbot.launch = wave_launch
    try:
        shared_w, rec_prog = asyncio.run(_run_wave_scenario())
        # 1) Wave #2 (`Wave6_Bot`) must start ONLY AFTER `Wave5_Bot` entered 100% (`in_world=True`) + >=2.0s cooldown!
        wave5_world_t = world_ready_times.get("Wave5_Bot", 0.0)
        wave6_start_t = (launch_times.get("Wave6_Bot") or [0.0])[0]
        gap = wave6_start_t - wave5_world_t
        check(
            "next wave waits for 100% in_world of previous 5 + >=2.0s cooldown",
            wave5_world_t > 0 and gap >= 1.95,
            round(gap, 3),
        )
        # 2) Transient `handshake_timeout` on `Wave3_Bot` retried in-place (reusing slot #3, no duplicate slot #7)
        check("transient handshake_timeout retried and entered", attempts_by_nick.get("Wave3_Bot") == 2, attempts_by_nick)
        check("slot reused cleanly (exactly 6 bot slots)", sorted(shared_w["bots"].keys()) == [1, 2, 3, 4, 5, 6], list(shared_w["bots"].keys()))
        # 3) Never reported transient queued_retry bot as 'Не работают: 1' during cooldown
        check(
            "queued_retry transient bot excluded from Не работают during wave cooldown",
            not any("Не работают: 1" in s for s in summary_during_retry),
            summary_during_retry,
        )
    finally:
        main.rakbot.launch = prev_launch


_test_wave_waits_100pct_in_world_and_retries_transient_drops()


def _test_vip_slash_v_texts_settings_and_message_handler():
    prev_data = main.rakbot.DATA
    temp_data = ROOT / "vip_text_settings"
    temp_data.mkdir(parents=True, exist_ok=True)
    main.rakbot.DATA = temp_data
    screens = []

    async def fake_show_screen(_update, text, reply_markup=None):
        screens.append((text, reply_markup))

    prev_show_screen = main.show_screen
    main.show_screen = fake_show_screen
    try:
        class _Ctx:
            user_data = {"step": "message_texts"}
            bot_data = {}

        # 1) `/v <текст>` VIP chat lines + normal lines are saved and loaded properly
        ctx = _Ctx()
        asyncio.run(
            main.receive_message_settings(
                None,
                ctx,
                "/v Всем привет в VIP чате!\n/v Куплю бизнес на ЗБТ2\nОбычное сообщение в чат",
            )
        )
        texts, interval = main.message_options()
        check(
            "/v VIP chat texts saved and loaded in Settings -> Texts",
            texts == [
                "/v Всем привет в VIP чате!",
                "/v Куплю бизнес на ЗБТ2",
                "Обычное сообщение в чат",
            ],
            texts,
        )
        check("step cleared after accepting /v texts", ctx.user_data.get("step") is None, ctx.user_data)

        # 2) Bare `/v` without message body is rejected without overwriting saved list
        ctx.user_data["step"] = "message_texts"
        asyncio.run(main.receive_message_settings(None, ctx, "/v\n"))
        texts_after_bad, _ = main.message_options()
        check("bare /v without body rejected cleanly", texts_after_bad == texts, texts_after_bad)

        # 3) Verify private TEXT filter without ~filters.COMMAND matches `/v Привет`
        from telegram import Message, Chat, User, Update
        import datetime as _dt
        slash_msg = Message(
            message_id=1,
            date=_dt.datetime.now(_dt.timezone.utc),
            chat=Chat(id=123, type="private"),
            from_user=User(id=123, first_name="U", is_bot=False),
            text="/v Привет VIP чат",
        )
        flt = main.filters.ChatType.PRIVATE & main.filters.TEXT
        check("MessageHandler filter accepts '/v Привет VIP чат'", bool(flt.check_update(Update(update_id=1, message=slash_msg))))
    finally:
        main.show_screen = prev_show_screen
        main.rakbot.DATA = prev_data


_test_vip_slash_v_texts_settings_and_message_handler()


def _test_broadcast_manage_syncs_both_follow_and_repeat_via_fast_state():
    enqueued = []

    class _HandleProc:
        state_snapshot = {
            "state": "authenticated",
            "in_world": True,
            "cbt2_autotext_ready": True,
            "follow_target": None,
            "repeat_target": None,
        }
        def poll(self):
            return None
        def enqueue_control(self, request):
            enqueued.append((request.get("action"), request.get("value")))
            return True

    folder = ROOT / "bcast_manage_bot"
    folder.mkdir(parents=True, exist_ok=True)
    st_file = folder / "status.json"
    st_file.write_text("{}", encoding="utf-8")
    shared_m = {
        "follow_target": "Follow_Nick",
        "repeat_target": "Repeat_Nick",
        "bots": {1: {"process": _HandleProc(), "status": st_file, "nick": "Bot_One"}},
    }
    sent_cnt = main.broadcast_manage(shared_m)
    check(
        "broadcast_manage queues BOTH follow and repeat via fast state_snapshot",
        sent_cnt == 2 and enqueued == [("follow", "Follow_Nick"), ("repeat", "Repeat_Nick")],
        (sent_cnt, enqueued),
    )


_test_broadcast_manage_syncs_both_follow_and_repeat_via_fast_state()


def _test_new_dodge_accounts_section_5_streams_json_export_and_status_isolation():
    import os
    import shutil
    import time
    from pathlib import Path

    dodge_tmp = Path(tempfile.mkdtemp(prefix="bbot-dodge-test-"))
    prev_data = main.rakbot.DATA
    prev_launch = main.rakbot.launch
    prev_stop_proc = main.stop_process
    prev_res = main.resource_snapshot
    prev_stagger = main.NEW_DODGE_LAUNCH_STAGGER_SEC
    prev_next_delay = main.NEW_DODGE_NEXT_ACCOUNT_DELAY_SEC
    prev_owner = os.environ.get("BOT_OWNER_ID")
    os.environ["BOT_OWNER_ID"] = "777"

    sent_screens = []
    sent_docs = []
    launch_calls = []
    active_now = 0
    max_active_seen = 0

    class _FakeMsg:
        def __init__(self, text="", reply_markup=None):
            self.text = text
            self.reply_markup = reply_markup
            self.has_protected_content = False

        async def edit_text(self, text, reply_markup=None, **kw):
            self.text = text
            self.reply_markup = reply_markup
            sent_screens.append((text, reply_markup))
            return self

    class _FakeChat:
        id = 777
        type = "private"

        async def send_message(self, text, reply_markup=None, **kw):
            m = _FakeMsg(text, reply_markup)
            sent_screens.append((text, reply_markup))
            return m

        async def send_document(self, document, filename=None, caption=None, **kw):
            raw = document.read()
            sent_docs.append((filename, caption, json.loads(raw.decode("utf-8"))))

    class _FakeQuery:
        def __init__(self, data, message):
            self.data = data
            self.message = message

        async def answer(self, *a, **kw):
            pass

        async def edit_message_text(self, text, reply_markup=None, **kw):
            return await self.message.edit_text(text, reply_markup=reply_markup, **kw)

    class _FakeUser:
        id = 777

    class _FakeUpdate:
        def __init__(self, cb_data=None, msg=None):
            self.effective_user = _FakeUser()
            self.effective_chat = _FakeChat()
            self.effective_message = msg or _FakeMsg()
            self.callback_query = _FakeQuery(cb_data, self.effective_message) if cb_data else None

    class _FakeCtx:
        def __init__(self):
            self.bot_data = {"bots": {}}
            self.user_data = {}
            self.args = []

    class _DodgeProc:
        def __init__(self, idx, status_file, dodge_hits):
            self.pid = 20000 + idx
            self._alive = True
            self._polls = 0
            self._dodge_hits = dodge_hits
            self._status_file = status_file
            self.state_snapshot = {
                "state": "authenticated",
                "in_world": True,
                "cbt2_autotext_ready": False,
                "cbt2_state": "case_open_spin",
                "cbt2_dodge_won": False,
                "cbt2_dodge_count": 0,
                "cbt2_cases_opened": 1,
                "cbt2_prizes_rolled": 10,
                "cbt2_reward_verified": False,
            }

        def poll(self):
            self._polls += 1
            if self._polls >= 3:
                self.state_snapshot = {
                    "state": "authenticated",
                    "in_world": True,
                    "cbt2_autotext_ready": True,
                    "cbt2_state": "done",
                    "cbt2_dodge_won": self._dodge_hits > 0,
                    "cbt2_dodge_count": self._dodge_hits,
                    "cbt2_cases_opened": 4,
                    "cbt2_prizes_rolled": 37,
                    "cbt2_reward_verified": True,
                    "cbt2_reward_sample_names": ["S-RT Stormhawk"] if self._dodge_hits else ["12 EXP"],
                }
                self._status_file.write_text(
                    json.dumps({
                        "state": "authenticated",
                        "in_world": True,
                        "cbt2_setup": {
                            "enabled": True,
                            "goal": "holiday_dodge",
                            "state": "done",
                            "dodge_won": self._dodge_hits > 0,
                            "dodge_count": self._dodge_hits,
                            "cases_opened": 4,
                            "total_prizes_rolled": 37,
                            "reward_verified": True,
                            "reward_items_total": 1,
                            "reward_sample_names": ["S-RT Stormhawk"] if self._dodge_hits else ["12 EXP"],
                        },
                    }),
                    encoding="utf-8",
                )
            return None if self._alive else 0

        def stop(self, timeout=2.0):
            nonlocal active_now
            if self._alive:
                self._alive = False
                active_now = max(0, active_now - 1)

    def _extract_cb_data(markup):
        if markup is None:
            return []
        return [[btn.callback_data for btn in row] for row in markup.inline_keyboard]

    try:
        main.rakbot.DATA = dodge_tmp
        (dodge_tmp / "settings.json").write_text(
            json.dumps({"auto_upgrade": True, "proxy": True}), encoding="utf-8"
        )
        main.resource_snapshot = lambda _shared: None
        main.NEW_DODGE_LAUNCH_STAGGER_SEC = 0.0
        main.NEW_DODGE_NEXT_ACCOUNT_DELAY_SEC = 0.05

        def _fake_dodge_launch(ip, port, nick, mode, password=None, proxy=None, tutorial=False,
                               tutorial_test=False, *,
                               auto_upgrade=None, cbt2_goal="vip_level3", profile_root=None):
            nonlocal active_now, max_active_seen
            idx = len(launch_calls) + 1
            # Account #2 wins 1 Dodge, Account #5 wins 2 Dodges -> 3 cars across 2 accounts
            hits = 1 if idx == 2 else (2 if idx == 5 else 0)
            launch_calls.append({
                "idx": idx,
                "ip": ip,
                "port": port,
                "nick": nick,
                "password": password,
                "mode": mode,
                "proxy": proxy,
                "tutorial": tutorial,
                "auto_upgrade": auto_upgrade,
                "cbt2_goal": cbt2_goal,
                "profile_root": profile_root,
                "hits": hits,
            })
            base_dir = Path(profile_root) if profile_root is not None else (dodge_tmp / "profiles")
            folder = base_dir / f"{ip}_{port}_{nick}"
            folder.mkdir(parents=True, exist_ok=True)
            st_path = folder / "status.json"
            st_path.write_text("{}", encoding="utf-8")
            active_now += 1
            if active_now > max_active_seen:
                max_active_seen = active_now
            # Keep bots alive briefly so all 5 streams overlap concurrently
            time.sleep(0.08)
            return _DodgeProc(idx, st_path, hits), st_path

        async def _fake_stop(entry):
            entry["process"].stop()

        main.rakbot.launch = _fake_dodge_launch
        main.stop_process = _fake_stop

        async def _scenario():
            ctx = _FakeCtx()
            base_msg = _FakeMsg()

            # 1) Section "Аккаунты" includes "🏎 New Dodge" (`dodge:menu`)
            await main.button_callback(_FakeUpdate("section:accounts", base_msg), ctx)
            acc_buttons = _extract_cb_data(base_msg.reply_markup)
            check(
                "Accounts section contains 'dodge:menu' button",
                ["dodge:menu"] in acc_buttons,
                acc_buttons,
            )

            # 2) Initial "New Dodge" screen has ONLY Старт and Назад
            await main.button_callback(_FakeUpdate("dodge:menu", base_msg), ctx)
            idle_buttons = _extract_cb_data(base_msg.reply_markup)
            check(
                "Initial New Dodge screen has only Старт and Назад",
                idle_buttons == [["dodge:start"], ["section:accounts"]],
                idle_buttons,
            )

            # 3) Press "Старт" -> 5 streams connect strictly to 80.66.82.19:7030 ignoring auto_upgrade
            await main.button_callback(_FakeUpdate("dodge:start", base_msg), ctx)
            active_buttons = _extract_cb_data(base_msg.reply_markup)
            check(
                "Running New Dodge screen shows Стоп and Выслать json",
                ["dodge:stop", "dodge:json"] in active_buttons,
                active_buttons,
            )

            # Wait until >= 7 accounts have registered across the 5 streams
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                reg_now = (ctx.bot_data.get("dodge_runner") or {}).get("registered_count", 0)
                if reg_now >= 7 and max_active_seen >= 5:
                    break
                await asyncio.sleep(0.05)

            # 4) Verify /status does NOT show any New Dodge accounts while running!
            status_msg = _FakeMsg()
            await main.status_command(_FakeUpdate(None, status_msg), ctx)
            check(
                "Status section does NOT contain New Dodge accounts while running",
                "RakBot не запущен" in (sent_screens[-1][0] if sent_screens else "")
                and ctx.bot_data.get("bots") == {},
                (sent_screens[-1][0] if sent_screens else "", ctx.bot_data.get("bots")),
            )

            # 5) Press "Выслать json" while running -> sends JSON with ONLY nick & password of winners
            await main.button_callback(_FakeUpdate("dodge:json", base_msg), ctx)
            check("JSON document sent on dodge:json", len(sent_docs) == 1, sent_docs)
            fname, _cap, exported = sent_docs[-1]
            expected_winners = [
                {"nick": c["nick"], "password": c["password"]}
                for c in launch_calls
                if c["hits"] > 0
            ]
            check("Exported filename is new_dodge_accounts.json", fname == "new_dodge_accounts.json", fname)
            check(
                "Exported JSON has ONLY nick & password for Dodge SRT Tomahawk winners",
                sorted(exported, key=lambda item: item["nick"].casefold())
                == sorted(expected_winners, key=lambda item: item["nick"].casefold())
                and len(exported) == 2
                and all(set(item.keys()) == {"nick", "password"} for item in exported),
                (exported, expected_winners),
            )

            # 6) Press "Стоп" -> stops all 5 streams and cleans up temp worker directories
            await main.button_callback(_FakeUpdate("dodge:stop", base_msg), ctx)
            check("Dodge runner stopped after dodge:stop", not main.is_dodge_running(ctx.bot_data))
            check(
                "Status display shows 3 cars won, registered/completed/failed account stats, and rolled prizes",
                "Выбито машин (Dodge SRT Tomahawk): 3" in base_msg.text
                and "Зарегистрировано аккаунтов:" in base_msg.text
                and "Завершено аккаунтов:" in base_msg.text
                and "Ошибок:" in base_msg.text
                and "Прокручено призов:" in base_msg.text
                and "Последние награды /reward:" in base_msg.text,
                base_msg.text,
            )
            check(
                "5 concurrent streams launched strictly to 80.66.82.19:7030 with auto_upgrade=False & proxy=None",
                max_active_seen == 5
                and len(launch_calls) >= 7
                and all(
                    c["ip"] == "80.66.82.19"
                    and c["port"] == 7030
                    and c["mode"] == "auto"
                    and c["proxy"] is None
                    and c["auto_upgrade"] is False
                    and c["cbt2_goal"] == "holiday_dodge"
                    for c in launch_calls
                ),
                (max_active_seen, launch_calls[:3]),
            )
            check(
                "No profiles created in DATA/profiles and dodge_workers cleaned up",
                not (dodge_tmp / "profiles").exists() and not (dodge_tmp / "dodge_workers").exists(),
            )

        asyncio.run(_scenario())
    finally:
        main.rakbot.DATA = prev_data
        main.rakbot.launch = prev_launch
        main.stop_process = prev_stop_proc
        main.resource_snapshot = prev_res
        main.NEW_DODGE_LAUNCH_STAGGER_SEC = prev_stagger
        main.NEW_DODGE_NEXT_ACCOUNT_DELAY_SEC = prev_next_delay
        if prev_owner is None:
            os.environ.pop("BOT_OWNER_ID", None)
        else:
            os.environ["BOT_OWNER_ID"] = prev_owner
        shutil.rmtree(dodge_tmp, ignore_errors=True)


_test_new_dodge_accounts_section_5_streams_json_export_and_status_isolation()

main.rakbot.launch = _ORIG_RAKBOT_LAUNCH
main.stop_process = _ORIG_STOP_PROCESS
main.resource_snapshot = _ORIG_RESOURCE_SNAPSHOT
main.proxy_enabled = _ORIG_PROXY_ENABLED
main.pick_proxy = _ORIG_PICK_PROXY

summary()
