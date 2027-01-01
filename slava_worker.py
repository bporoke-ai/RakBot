"""Run the RakBot Slava storyline in the dedicated quest client process."""
import json
import math
import os
import re
import signal
import sys
import time
from collections import deque
from threading import Lock
from pathlib import Path
from game_interaction import CONTEXT_INTERACTION, InteractionReply, nearby_interaction_points, sync_standing
from transport_diagnostics import TutorialTransportDiagnostics
from story_guard import StoryGuard, skip_label
from story_actions import StoryActions, dialog_choice, foreman_answer, ITEM_TASKS, BUY_TASKS
from story_interfaces import StoryMenus
from story_transport import BOARDING, ENTER_CAR, StoryTransport
from story_drive import SlavaDrive
from story_station import canister_pickup
from story_styling import garage_marker
from story_routes import RecordedRoute
from story_shop import (SHOP_EXITS, SHOP_STAGES, ShopVisit, at_cashier,
                        shop_marker, shop_object, shop_parking)
from story_kiosk import (FOOD_GUIDE_ID, GUIDE_CLOSE_PACKET, KIOSK_GUIDE_INTERFACE, KioskRun,
                         START as KIOSK_START, decode_food_rows)
from story_gps import GPSFeed, DRIVE_TASKS, point as world_point
from story_mine_adapter import MineAdapter
from slava_routes import APPROACH_TASK, ARRIVAL, SpawnApproach, station_spawn_choice
from tutorial import (SLAVA_TASKS, normalize, npc_answer, walk_target,
                      slava_map_target, slava_interaction_ready, slava_live_goal, is_slava_label, KIOSK_TASK)


# Only the fixed version fields from the Dec 26 CLIENT_JOIN, before the nickname length.
JOIN_VERSION = bytes.fromhex("864A8B6B016B06000000")


def configure_client_join(session):
    """Keep the original quest client's version header on this session only."""
    from samp.constants import RPC
    from samp.packets import PacketBuilder, RPCBuilder

    def send_join():
        data, bits = RPCBuilder.payload_client_join(session.nickname, session._server_challenge)
        if not data.startswith((bytes.fromhex("864A8B6B026906000000"), bytes.fromhex("874A8B6B020B06000000"))):
            raise ValueError("Unexpected PyRakBR CLIENT_JOIN layout")
        payload = JOIN_VERSION + data[len(JOIN_VERSION):]
        packet = PacketBuilder.rpc(RPCBuilder.create(RPC.CLIENT_JOIN, payload, bits))
        session._sender.send(packet, rpc_name="client_join")

    session.send_rpc_client_join = send_join


def slava_dialog_allows_interaction(dialog):
    """Accept only the observed empty ID-0/style-0 snapshot for this task."""
    if dialog is None:
        return True
    if not isinstance(dialog, dict):
        return False
    if dialog.get("dialog_id") in (None, -1, 65535):
        return True
    return (dialog.get("dialog_id") == 0 and dialog.get("dialog_style") == 0
            and all(isinstance(dialog.get(field), str) and not dialog[field].strip()
                    for field in ("dialog_title", "dialog_info", "dialog_button1", "dialog_button2")))


def slava_interaction_diagnostics(task, character, icons, labels, frozen, stage, attempted, npc_pending,
                                  approach=None):
    """Report readiness from the latest snapshot without changing the action."""
    if normalize(task) != APPROACH_TASK or not character:
        return None
    dialog = character.get("dialog") or {}
    dialog_id = dialog.get("dialog_id")
    checks = {
        "npc_pending": not npc_pending,
        "stage": stage in ("waiting_checkpoint", "walk_started"),
        "frozen": frozen is False,
        "sync": character.get("sync") == "onfoot",
        "target": character.get("target") is None,
        "already_attempted": not attempted,
        "dialog_id": slava_dialog_allows_interaction(dialog),
        "route": not approach or approach.allow_fallback or approach.ready,
        "npc_distance_or_label": slava_interaction_ready(
            task, icons, labels, character.get("position"), approach.goal if approach else None),
    }
    return {
        "stage": stage,
        "attempted": attempted,
        "blocked_by": [key for key, passed in checks.items() if not passed],
        "saved_dialog": {
            "id": dialog_id,
            "style": dialog.get("dialog_style"),
            "has_title": bool(str(dialog.get("dialog_title") or "").strip()),
            "has_text": bool(str(dialog.get("dialog_info") or "").strip()),
            "has_button1": bool(str(dialog.get("dialog_button1") or "").strip()),
            "has_button2": bool(str(dialog.get("dialog_button2") or "").strip()),
            "actual_open": "unknown",
            "blocks_tutorial": not checks["dialog_id"],
        },
    }


def is_tutorial_confirmation(dialog):
    if not isinstance(dialog, dict) or dialog.get("dialog_id") in (None, -1, 65535):
        return False

    def normalize(value):
        return " ".join(re.sub(r"\{[0-9A-Fa-f]{6,8}\}", "", str(value or "")).casefold().split())

    return (
        normalize(dialog.get("dialog_title")) == "прекратить обучение?"
        and normalize(dialog.get("dialog_button1")) == "прекратить"
        and normalize(dialog.get("dialog_button2")) == "вернуться в обучение"
        and "прекратить обучение" in normalize(dialog.get("dialog_info"))
    )


def kiosk_delivery_confirmed(diagnostics, pickup):
    packets = diagnostics.snapshot()["packets"]
    return all(packets.get(name, {}).get("ack_at") for name in (
        f"kiosk_interact_{pickup}", f"kiosk_interact_{CONTEXT_INTERACTION}", "kiosk_guide_87"))


def configure_guide_delivery():
    """Only the guide close skips ordering. Keep the usual UI priority and channel."""
    from samp.constants import PacketReliability
    from samp.sender import PACKET_DELIVERY

    _, priority, channel = PACKET_DELIVERY["interface_sync"]
    PACKET_DELIVERY[GUIDE_CLOSE_PACKET] = (PacketReliability.RELIABLE, priority, channel)


def worker(profile, mode, *, engine, source_story=None, handle=None, proxy=None):
    tutorial = True
    story_mode = bool(tutorial)
    if source_story is None:
        source_story = os.environ.get("RAKBOT_SLAVA_ENGINE", "source") != "legacy"
    source_story = story_mode and source_story
    archive = None
    # ``archive`` describes only the 30-stage Uncle Slav intro.  For new
    # accounts a separate controller owns the remaining quests after its
    # reward is verified.  SLAVA REG (existing accounts) instead exits right
    # after that verified reward — see intro_complete in the main loop.
    post_quests = None
    post_paused = False
    post_finishing = False
    post_exit_started = None
    story_started = False
    # Only the dedicated quest client with an existing profile is SLAVA REG.
    slava_reg = mode == "existing"
    story_guard = StoryGuard(allow_kiosk_start=slava_reg) if story_mode else None
    story_actions = StoryActions.load(levelup_story=story_mode) if tutorial else None
    transport = StoryTransport() if story_mode else None
    recording = RecordedRoute(clock=time.monotonic) if story_mode else None
    drive = SlavaDrive(clock=time.monotonic) if story_mode else None
    shop_visit = None
    if tutorial:
        story_actions.order_file = profile.with_name("kiosk_order.pending")
    menus = StoryMenus() if story_mode else None
    kiosk_run = None
    last_kiosk_run = None
    slava_stand = None
    mine_adapter = MineAdapter(story_actions.config.get("mine_adapter")) if story_mode else None
    story_disconnected = False
    from rakbot import LocalEventEmitter, ensure_engine_runtime

    HeadlessBot = ensure_engine_runtime(engine)
    from core.bitstream import BitStream
    from logic.json_ui import JsonUIConfig
    from logic.registration import RegistrationConfig
    from samp.constants import RPC
    from samp.interfaces import InterfaceID, build_json_packet
    from samp.packets import PacketBuilder
    from samp.parsers import RPC_PARSERS, RPCParser
    from samp.sync import PlayerSyncScheduler
    if source_story:
        from slava_source.driver import SourceStory, StorySync, COMMANDS

    emitter = LocalEventEmitter()
    account = json.loads(profile.read_text())
    if handle is None:
        proxy = os.environ.pop("_BBOT_WORKER_PROXY", None)
    status = profile.with_name("status.json")
    stopping = False
    request = status.with_name("spawn_request.json")
    control_request = status.with_name("control_request.json")
    events = deque(maxlen=12)
    lock = Lock()
    spawn_options = None
    spawn_queued = False
    spawn_sent = False
    spawn_number = 0
    last_task_key = None
    approach = SpawnApproach(slava_reg=slava_reg)
    approach_after_scene = False
    server_position = None
    auth_block = None
    server_queue = False
    server_queue_text = None
    network_failure = None
    last_failure = None
    screen = {}
    buttons = {}
    textdraws = {}
    recent_text = deque(maxlen=30)
    unknown_ui = deque(maxlen=15)
    interface_events = deque(maxlen=20)
    interaction_events = deque(maxlen=20)
    interaction_reply = InteractionReply()
    private_interfaces = {InterfaceID.AUTH, InterfaceID.SPAWN_SELECT, getattr(InterfaceID, "PASSWORD", 50)}
    background_interfaces = {InterfaceID.QUEST_TASK, InterfaceID.NOTIFICATION, InterfaceID.CALL_NOTIFICATION,
                             InterfaceID.CINEMATIC}
    tutorial_seen = False
    tutorial_quest_active = False
    tutorial_skip_attempted = False
    tutorial_skip_error = False
    tutorial_confirmation_attempted = False
    tutorial_confirmation_sent = False
    unknown_rpcs = {}
    tutorial_task = None
    world_seen = False
    tutorial_walk_attempted = False
    tutorial_interaction_attempted = False
    tutorial_walk_state = "waiting_checkpoint"
    tutorial_last_point = None
    tutorial_npc = None
    tutorial_npc_answered = None
    tutorial_trace = deque(maxlen=80)
    transport_diagnostics = TutorialTransportDiagnostics()
    kiosk_v4 = (getattr(KioskRun, "version", None) == 4
                and getattr(story_actions, "kiosk_version", None) == 4
                and callable(getattr(transport_diagnostics, "begin_kiosk", None)))
    if story_actions is not None:
        def trace_food_request(item_id):
            payload = build_json_packet(InterfaceID.SHOP_FOOD, {"t": 1, "r": item_id})
            transport_diagnostics.watch(payload, f"kiosk_food_{item_id}")

        story_actions.trace_food_request = trace_food_request
        if kiosk_v4:
            story_actions.kiosk_delivered = lambda pickup: kiosk_delivery_confirmed(transport_diagnostics, pickup)
    npc_keys = set()
    frozen = None
    checkpoint = None
    race_checkpoint = None
    map_icons = {}
    story_gps_feed = GPSFeed()
    nearby_labels = []
    nearby_pickups = []
    pickup_scan = None
    next_label_scan = 0.0
    inventory = None
    players_view = None
    control_result = None
    arrival_interaction = None
    character = None
    def clean(value):
        value = str(value or "").replace(account["password"], "[скрыто]")
        if proxy:
            value = value.replace(proxy, "[прокси скрыт]")
        return value[:1800]

    def check_completion(text):
        # Called under the event lock, only for text from game interfaces.
        if story_mode and story_guard.confirm_completion(text):
            tutorial_trace.append("Игра подтвердила завершение стартового обучения")

    def activate_post_quests():
        """Hand over from either intro driver without mixing action queues."""
        nonlocal post_quests, kiosk_run, slava_stand, tutorial_npc
        if post_quests is not None or bot is None:
            return post_quests
        if archive is not None:
            # SourceStory requires its verified final reward.  The legacy
            # StoryGuard path has a separate, explicit final-game confirmation.
            if not archive.verified_reward():
                return None
        elif story_guard is None or not story_guard.completed:
            return None
        from post_quests import PostQuestController

        post_quests = PostQuestController(
            trace=lambda message: tutorial_trace.append(clean(message)),
        )
        post_quests.start(bot.api)
        # The intro drivers otherwise keep their own final-reward state and can
        # queue more actions.  The post controller has a 20 s grace period for
        # the final notifications, just like the ZIP GUI.
        for action in (
            lambda: archive.command("tutorial_pause") if archive is not None else None,
            lambda: recording.stop(bot.api),
            lambda: drive.stop(bot.api),
            lambda: transport.stop_return(bot.api),
        ):
            try:
                action()
            except Exception as exc:
                tutorial_trace.append("Дядя Слава · остановка Intro: " + type(exc).__name__)
        kiosk_run = slava_stand = tutorial_npc = None
        npc_keys.clear()
        menus.enter(None)
        story_gps_feed.enter(None)
        tutorial_trace.append("Дядя Слава · вводное обучение завершено; запущена полная постсюжетная цепочка")
        return post_quests

    def tick_post_quests(api, *, ready):
        """Tick the post controller with a fresh, non-sensitive snapshot."""
        if post_quests is None:
            return None
        position = interior = sync_state = None
        try:
            position = world_point(api.getbotposition())
        except Exception:
            pass
        try:
            interior = api.getbotinterior()
        except Exception:
            pass
        try:
            sync_state = api.getbotsyncstate()
        except Exception:
            pass
        return post_quests.tick(
            api, ready=ready, position=position, interior=interior, sync=sync_state,
        )

    def set_screen(key, text, choices=()):
        with lock:
            if key in {"Уведомление", "Боковое уведомление", "Реплика NPC"}:
                check_completion(text)
            screen[key] = clean(text)
            buttons[key] = [clean(choice) for choice in choices if choice][:50]

    def strings(value, depth=0):
        if depth > 4:
            return []
        if isinstance(value, str):
            return [clean(value)] if value.strip() else []
        if isinstance(value, dict):
            result = []
            for key, item in list(value.items())[:30]:
                if str(key).lower() not in {"password", "pass", "token", "email", "secret", "auth"}:
                    result.extend(strings(item, depth + 1))
            return result[:20]
        if isinstance(value, list):
            return [text for item in value[:20] for text in strings(item, depth + 1)][:20]
        return []

    def looks_like_server_queue(message):
        plain = re.sub(r"\\{[0-9A-Fa-f]{6,8}\\}", "", str(message or "")).casefold()
        markers = (
            "queue", "in queue", "position in queue", "waiting queue",
            "очеред", "в очереди", "место в очереди", "ожидайте своей очереди",
            "сервер заполнен", "server is full", "server full", "please wait",
        )
        return any(marker in plain for marker in markers)

    @emitter.on("onShowChat", sync=True)
    def on_chat(api, message):
        nonlocal server_queue, server_queue_text
        if post_quests is not None:
            post_quests.observe_chat(message)
        with lock:
            if looks_like_server_queue(message):
                server_queue = True
                server_queue_text = clean(message)[:300]
                note("Сервер сообщил об очереди: " + server_queue_text)
            elif server_queue and any(token in str(message or "").casefold()
                                      for token in ("добро пожал", "welcome", "успеш", "вы вошли")):
                server_queue = False
                server_queue_text = None
                note("Ожидание очереди завершено")
            recent_text.append("Чат: " + clean(message))

    def observe_food_offer(text):
        if kiosk_run is not None:
            kiosk_run.receive_food_notice(text)

    @emitter.on("OnSetMoney", sync=True)
    def on_money(api, amount):
        if archive and amount == 20_000:
            archive.money_added(amount, api.getbotmoney())

    @emitter.on("OnGameText", sync=True)
    def on_game_text(api, style, duration, text):
        if post_quests is not None:
            post_quests.observe_chat(text)
        with lock:
            check_completion(text)
            recent_text.append("GameText: " + clean(text))
            if text:
                interaction_reply.observe("game_text", style, "сообщение", clean(text)[:120], menu=False)
            observe_food_offer(text)

    @emitter.on("onShowDialog", sync=True)
    def on_dialog(api, dialog_id, style, title, info, button1, button2):
        if post_quests is not None:
            post_quests.observe_dialog(title, info, button1, button2)
        set_screen("Диалог", f"{title or ''}\n{info or ''}", (button1, button2))
        with lock:
            if dialog_id not in (None, -1, 65535) and (title or info or button1 or button2):
                interaction_reply.observe("dialog", dialog_id, "открытие", clean(title or "Диалог")[:120])
            if story_mode:
                story_actions.shop_dialog_shown(menus.stage, dialog_id, style, title, info, button1, button2,
                                                 api=api)

    @emitter.on("OnShowTextDraw", sync=True)
    def on_textdraw(api, textdraw_id, info):
        if post_quests is not None:
            post_quests.observe_textdraw(textdraw_id, info.get("text", ""), info.get("selectable", False))
        with lock:
            textdraws[textdraw_id] = (clean(info.get("text")), bool(info.get("selectable")))
            if story_mode:
                observe_food_offer(info.get("text"))
            if info.get("selectable"):
                interaction_reply.observe("textdraw", textdraw_id, "кнопка",
                                          clean(info.get("text") or "TextDraw")[:120])

    @emitter.on("OnTextDrawSetString", sync=True)
    def on_textdraw_update(api, textdraw_id, text):
        if post_quests is not None:
            post_quests.observe_textdraw(textdraw_id, text, textdraws.get(textdraw_id, ("", False))[1])
        with lock:
            if textdraw_id in textdraws:
                textdraws[textdraw_id] = (clean(text), textdraws[textdraw_id][1])
                if story_mode:
                    observe_food_offer(text)

    @emitter.on("onHideTextDraw", sync=True)
    def on_textdraw_hide(api, textdraw_id):
        if post_quests is not None:
            post_quests.observe_textdraw_hide(textdraw_id)
        with lock:
            textdraws.pop(textdraw_id, None)

    @emitter.on("onNpcDialog", sync=True)
    def on_npc(api, name, text, model, choices):
        nonlocal tutorial_npc
        if post_quests is not None:
            post_quests.observe_npc(name, text, choices)
        labels = [f"{item.get('text') or '(без названия)'} (ID {item.get('key')})"
                  for item in choices if isinstance(item, dict)]
        set_screen("NPC", f"{name}\n{text}", labels)
        with lock:
            interaction_reply.observe("npc", InterfaceID.NPC_DIALOG, "диалог", clean(name or "NPC")[:120])
            npc_keys.clear()
            npc_keys.update(item["key"] for item in choices if isinstance(item, dict) and type(item.get("key")) is int)
            tutorial_npc = (name, text, choices)
            if tutorial:
                tutorial_trace.append(clean("NPC: " + str(name) + " | " + " | ".join(labels))[:400])

    @emitter.on("onDialogNPC", sync=True)
    def on_npc_line(api, duration, text, origin):
        set_screen("Реплика NPC", text)
        if story_mode:
            with lock:
                menus.shop_instruction(text)

    @emitter.on("onNotification", sync=True)
    def on_notification(api, text, button, has_button):
        if post_quests is not None:
            post_quests.observe_notification(text)
        set_screen("Уведомление", text, (button,) if has_button else ())
        if (shop_visit and menus.stage == "drive_shop" and not shop_visit.inside
                and normalize(text).replace("ё", "е").rstrip(".") == "прогресс сохранен"):
            pos = world_point(api.getbotposition())
            if pos and math.dist(pos, shop_visit.door) <= 3:
                shop_visit.progress_saved = True

    @emitter.on("onCallNotification", sync=True)
    def on_call_notification(api, header, text, button, notification_type):
        if post_quests is not None:
            post_quests.observe_notification(f"{header or ''}\n{text or ''}")
        set_screen("Боковое уведомление", f"{header}\n{text}", (button,))

    @emitter.on("OnFreeze", sync=True)
    def on_freeze(api, value):
        nonlocal frozen
        with lock:
            frozen = bool(value)

    @emitter.on("OnSetCheckpoint", sync=True)
    def on_checkpoint(api, x, y, z, radius):
        nonlocal checkpoint
        with lock:
            checkpoint = [x, y, z, radius]
            if story_mode:
                story_gps_feed.set_checkpoint(checkpoint)
                menus.shop_destination(checkpoint[:3])
            if tutorial:
                tutorial_trace.append(f"Checkpoint: {checkpoint}")

    @emitter.on("OnDisableCheckpoint", sync=True)
    def on_checkpoint_off(api):
        nonlocal checkpoint
        with lock:
            checkpoint = None
            if story_mode:
                story_gps_feed.set_checkpoint(None)

    @emitter.on("OnSetRaceCheckpoint", sync=True)
    def on_race_checkpoint(api, checkpoint_type, position, next_position, radius):
        nonlocal race_checkpoint
        with lock:
            race_checkpoint = {"type": checkpoint_type, "position": list(position),
                               "next": list(next_position), "radius": radius}
            if story_mode:
                story_gps_feed.set_race(race_checkpoint)
            if tutorial:
                tutorial_trace.append(f"RaceCheckpoint: {race_checkpoint}")

    @emitter.on("OnDisableRaceCheckpoint", sync=True)
    def on_race_checkpoint_off(api):
        nonlocal race_checkpoint
        with lock:
            race_checkpoint = None
            if story_mode:
                story_gps_feed.set_race(None)

    @emitter.on("onSetMapIcon", sync=True)
    def on_map_icon(api, icon_id, xyz, marker_type, style):
        if post_quests is not None:
            post_quests.observe_map_icon(icon_id, xyz, marker_type, style)
        with lock:
            marker = {"position": list(xyz), "type": marker_type, "style": style}
            if tutorial and map_icons.get(icon_id) != marker:
                tutorial_trace.append(f"MapIcon {icon_id}: {marker}")
            map_icons[icon_id] = marker
            if story_mode:
                story_gps_feed.set_icon(icon_id, marker)
                if marker_type == 85 and style == 0:
                    menus.shop_destination(xyz)

    @emitter.on("onRemoveMapIcon", sync=True)
    def on_map_icon_off(api, icon_id):
        with lock:
            map_icons.pop(icon_id, None)
            if story_mode:
                story_gps_feed.set_icon(icon_id, None)

    @emitter.on("OnOpenInventory", sync=True)
    def on_inventory(api, items, skin):
        nonlocal inventory
        with lock:
            # Only the full onReceiveJSON event includes inventory type and close state.
            inventory = clean(json.dumps(items, ensure_ascii=False))

    @emitter.on("DonatMenuOpen", sync=True)
    def on_donate_open(api, showcase_id, rubles, double, prizes, free_prize_seconds):
        with lock:
            if story_mode and menus.stage == "gift":
                menus.free_prize_seconds = free_prize_seconds

    @emitter.on("onRewardList", sync=True)
    def on_story_rewards(api, rewards):
        with lock:
            if story_mode and menus.stage == "gift":
                menus.rewards = list(rewards) if isinstance(rewards, list) else []

    @emitter.on("CaseMenuOpen", sync=True)
    def on_story_cases(api, available_cases):
        with lock:
            if story_mode and menus.stage == "gift":
                menus.cases = list(available_cases) if isinstance(available_cases, list) else []
                menus.prizes = []

    @emitter.on("CaseRewardOpen", sync=True)
    def on_story_prizes(api, prize_ids):
        with lock:
            if story_mode and menus.stage == "gift":
                menus.prizes = list(prize_ids) if isinstance(prize_ids, list) else []

    @emitter.on("OnCoordMoveEnd", sync=True)
    def on_move_end(api, movement, state):
        nonlocal arrival_interaction
        movement_id = movement.get("movement_id") if isinstance(movement, dict) else movement
        with lock:
            note("Движение завершено: " + clean(state))
            if arrival_interaction is not None and movement_id == arrival_interaction["movement"]:
                if state == "arrived":
                    arrival_interaction["ready"] = True
                else:
                    arrival_interaction = None
            if tutorial:
                tutorial_trace.append("Движение завершено: " + clean(state))

    def send_interaction(api, target, source, method="interact", nearby=()):
        with lock:
            request_record = interaction_reply.start(target, source, method, nearby)
        try:
            action = api.SendPickup if method == "pickup" else api.pickup_interact
            if action(target) is False:
                raise ValueError("Игровой движок отклонил нажатие")
        except Exception:
            with lock:
                interaction_reply.fail(request_record, "Игровой движок не принял нажатие")
            raise

    def send_kiosk_request(api, action, pickup_id):
        method = "pickup" if action == "pickup" else "interact"
        if story_mode and method == "pickup":
            row = api.getallpickups().get(pickup_id)
            target = world_point([row.get(k) for k in "xyz"]) if isinstance(row, dict) else None
            if not target or not sync_standing(api, target, 1.5, inside=False):
                return False
            if api.getallpickups().get(pickup_id) != row:
                return False
        rpc = "picked_up_pickup" if method == "pickup" else "picked_up_interact"
        label = "repeat" if action == "interact_after_guide" else action
        transport_diagnostics.watch(PacketBuilder.rpc_build(rpc, pickup_id),
                                    f"kiosk_{label}_{pickup_id}")
        send_interaction(api, pickup_id, "Ларёк", method)

    def manual_interaction(api, target=None):
        with lock:
            in_game = spawn_options is None and (world_seen or spawn_queued or server_position is not None)
            blocked = frozen is True
        if not in_game or world_point(api.getbotposition()) is None:
            raise ValueError("Персонаж ещё не появился в игре")
        if blocked:
            raise ValueError("Игра сейчас блокирует управление персонажем")
        nearby = nearby_interaction_points(api)
        if target is not None and (type(target) is not int or not any(row["id"] == target for row in nearby)):
            raise ValueError("Эта точка больше не видна рядом с персонажем")
        send_interaction(api, CONTEXT_INTERACTION if target is None else target,
                         "Управление", nearby=nearby)

    @emitter.on("onQuestTask", sync=True)
    def on_quest(api, text):
        nonlocal tutorial_seen, tutorial_quest_active
        nonlocal approach_after_scene, tutorial_task, last_task_key, kiosk_run, tutorial_npc, slava_stand, spawn_number
        nonlocal tutorial_walk_attempted, tutorial_walk_state, next_label_scan
        nonlocal story_started, tutorial_interaction_attempted, tutorial_last_point, tutorial_npc_answered
        set_screen("Задание", text)
        with lock:
            task = clean(text)
            if post_quests is not None:
                post_quests.observe_quest(task)
            task_key = normalize(task)
            if slava_reg and not task_key and last_task_key in (None, APPROACH_TASK):
                # An empty HUD refresh is not a new task. In particular it must
                # not put the first walk into the "start_required" state.
                return
            keep_meeting = (
                slava_reg and last_task_key is None and task_key == APPROACH_TASK
                and (tutorial_walk_state == "manual_stage"
                     or (tutorial_interaction_attempted and not tutorial_npc_answered)
                     or (tutorial_npc is not None and tutorial_npc[:2] != tutorial_npc_answered))
            )
            if task_key:
                if tutorial and task_key != last_task_key:
                    if task_key == APPROACH_TASK and last_task_key is None and tutorial_npc_answered and not keep_meeting:
                        # The southern intro can return to the start of the same path.
                        spawn_number += 1
                    if tutorial_npc and not keep_meeting and (archive or tutorial_npc[:2] == tutorial_npc_answered):
                        tutorial_npc = None
                        npc_keys.clear()
                    next_label_scan = 0.0
                    if (kiosk_run and kiosk_run.recorded and slava_stand is None
                            and task_key == "вернуться к дяде славе"):
                        slava_stand = KIOSK_START
                    kiosk_run = KioskRun(slava_stand, send_kiosk_request, story=story_mode) if task_key == KIOSK_TASK else None
                    if kiosk_run is not None and kiosk_v4:
                        transport_diagnostics.begin_kiosk()
                last_task_key = task_key
                if task_key != APPROACH_TASK:
                    approach_after_scene = False
            if task_key != normalize(tutorial_task) and not (
                    kiosk_run is not None and tutorial_walk_state == "manual_stage" and not tutorial_task):
                if tutorial:
                    tutorial_trace.append("Задание: " + task)
                if task_key == APPROACH_TASK:
                    next_label_scan = 0.0
                    nearby_labels.clear()
                if not keep_meeting:
                    tutorial_walk_attempted = False
                    tutorial_walk_state = "waiting_checkpoint"
                    tutorial_interaction_attempted = False
                    tutorial_last_point = None
                    tutorial_npc_answered = None
            if story_mode:
                story_guard.observe(task)
                stage = story_guard.snapshot()["stage_id"] if story_guard.allowed else None
                menus.enter(stage)
                if stage == "drive_shop" and task_key:
                    menus.shop_quest(visible=True)
                story_gps_feed.enter(stage)
                mine_adapter.enter(story_started and story_guard.allowed and story_guard.snapshot()["stage_id"] == "uniform")
                if story_guard.blocked:
                    tutorial_trace.append(story_guard.blocked)
                    tutorial_walk_state = "story_order_blocked"
                elif story_guard.unmapped:
                    tutorial_walk_state = "story_unknown_task"
            if story_mode and not story_started:
                story_started = story_guard.allowed and menus.stage in ("approach", "kiosk")
                if story_started and menus.stage == "kiosk":
                    tutorial_trace.append("Сервер подтвердил этап киоска при входе существующим персонажем")
                if not story_started:
                    tutorial_walk_state = "start_required"
            tutorial_quest_active = " ".join(str(text).casefold().split()) == "подойти к дяде славе"
            if tutorial_quest_active:
                tutorial_seen = True

            tutorial_task = task
            if archive and task_key and post_quests is None:
                archive.quest(task, menus.stage)

    def safe_interface_value(value, depth=0):
        if depth > 12:
            return "[ограничение вложенности]"
        if isinstance(value, dict):
            return {
                str(key).replace(account["password"], "[скрыто]"): (
                    "[скрыто]" if str(key).casefold() in
                    {"password", "pass", "token", "email", "secret", "auth", "authorization", "pwd", "p"}
                    else safe_interface_value(item, depth + 1)
                )
                for key, item in list(value.items())[:100]
            }
        if isinstance(value, list):
            return [safe_interface_value(item, depth + 1) for item in value[:100]]
        if isinstance(value, str):
            return value.replace(account["password"], "[скрыто]")[:1800]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if str(value) == account["password"]:
                return "[скрыто]"
        return value

    @emitter.on("onReceiveRPC", key=RPC.SCR_SET_VEHICLE_POS, sync=True)
    def on_vehicle_position(api, rpc_id, payload):
        # PyRakBR does not emit OnSetPosition for a vehicle-only correction.
        # This callback precedes the position update and the next sync step.
        if (post_quests is not None or not story_mode or not drive.mine_landed or drive.move_id is None
                or len(payload) < 14 or not transport.driving_assigned(api)):
            return
        vehicle = RPCParser.set_vehicle_pos(BitStream(payload))
        if vehicle and vehicle["vehicle_id"] == transport.car[0]:
            drive.on_position(api, world_point((vehicle["x"], vehicle["y"], vehicle["z"])))

    @emitter.on("onReceiveRPC", sync=True)
    def on_unknown_rpc(api, rpc_id, payload):
        if archive and post_quests is None:
            archive.rpc(rpc_id, payload)
        if not tutorial or type(rpc_id) is not int or rpc_id in RPC_PARSERS:
            return
        with lock:
            size = len(payload)
            key = (rpc_id, size)
            if key not in unknown_rpcs:
                if len(unknown_rpcs) >= 30:
                    unknown_rpcs.pop(next(iter(unknown_rpcs)))
                unknown_rpcs[key] = {"id": rpc_id, "bytes": size, "count": 0}
            item = unknown_rpcs[key]
            item["count"] += 1
            item["last"] = time.strftime("%H:%M:%S", time.gmtime())

    @emitter.on("onSendJSON", key=InterfaceID.CINEMATIC, sync=True)
    def on_cinematic_stop_queued(api, interface_id, data):
        if tutorial and data == {"t": 1}:
            transport_diagnostics.mark("cinematic_stop", "queued_at")

    @emitter.on("onSendJSON", key=KIOSK_GUIDE_INTERFACE, sync=True)
    def on_guide_queued(api, interface_id, data):
        if kiosk_run is not None and data == {"c": 1}:
            transport_diagnostics.mark("kiosk_guide_87", "queued_at")

    @emitter.on("onSendJSON", key=InterfaceID.SHOP_FOOD, sync=True)
    def on_food_queued(api, interface_id, data):
        if (kiosk_run is not None and isinstance(data, dict) and data.get("t") == 1
                and type(data.get("r")) is int):
            transport_diagnostics.mark(f"kiosk_food_{data['r']}", "queued_at")

    # PyRakBR calls onReceivePacket before attempting to decode the interface JSON.
    @emitter.on("onReceivePacket", key=0x1B, sync=True)
    def on_interface_packet(api, packet_id, payload):
        if len(payload) < 2:
            return
        interface_id = int.from_bytes(payload[:2], "little")
        with lock:
            tracking = interaction_reply.active()
            if tracking and interface_id not in private_interfaces:
                interaction_reply.observe_wire(interface_id, len(payload))
            current = kiosk_run
            if interface_id != InterfaceID.SHOP_FOOD or (not tracking and current is None):
                return
            if current is not None:
                current.menu_packets += 1
        rows = decode_food_rows(payload)
        if rows and current is kiosk_run:
            on_ui(api, InterfaceID.SHOP_FOOD, rows)

    @emitter.on("onReceiveJSON", sync=True)
    def on_ui(api, interface_id, data):
        nonlocal tutorial_quest_active, tutorial_task, tutorial_npc
        nonlocal tutorial_walk_attempted, tutorial_walk_state
        if interface_id == InterfaceID.SHOP_FOOD and isinstance(data, list):
            data = {"items": data}
        if interface_id == InterfaceID.AUTH or not isinstance(data, dict):
            return
        if post_quests is not None:
            post_quests.observe_ui(interface_id, data)
        if archive and post_quests is None:
            # The worker owns the initial meeting in both engines. Do not let
            # the relay independently schedule a reply to the first button.
            meeting = (slava_reg and interface_id == InterfaceID.NPC_DIALOG
                       and last_task_key in (None, APPROACH_TASK))
            if interface_id != InterfaceID.QUEST_TASK and not meeting:
                archive.screen(interface_id, data)
        elif story_mode and post_quests is None:
            mine_adapter.receive(api, interface_id, data)
        if tutorial and interface_id == InterfaceID.CINEMATIC:
            transport_diagnostics.cinematic_update({"o": data.get("o"), "c": data.get("c"),
                                                    "ur": clean(data.get("ur"))})
        names = {InterfaceID.NPC_DIALOG: "NPC", InterfaceID.DIALOG_NPC: "Реплика NPC",
                 InterfaceID.NOTIFICATION: "Уведомление", InterfaceID.CALL_NOTIFICATION: "Боковое уведомление",
                 InterfaceID.QUEST_TASK: "Задание", InterfaceID.CINEMATIC: "Катсцена",
                 InterfaceID.DIALOG_MENU: "Диалог", InterfaceID.SHOP_FOOD: "Меню еды",
                 InterfaceID.REWARD: "Награды", InterfaceID.INVENTORY: "Инвентарь",
                 InterfaceID.CASES: "Кейсы", getattr(InterfaceID, "DONATE_MENU", 22): "Донат-меню"}
        with lock:
            if story_mode:
                if menus.stage == "drive_style" and interface_id == InterfaceID.NOTIFICATION:
                    menus.garage.progress(data, api.getbotposition(), transport.driving_assigned(api))
                if not archive and post_quests is None:
                    menus.receive(interface_id, data, InterfaceID)
                if interface_id == InterfaceID.DONATE_MENU and data.get("c") == 1:
                    menus.free_prize_seconds = None
                if interface_id == KIOSK_GUIDE_INTERFACE and data.get("o") == 1:
                    for value in strings(data):
                        check_completion(value)
                if interface_id == KIOSK_GUIDE_INTERFACE:
                    names[interface_id] = "Сюжетная подсказка"
            if kiosk_run is not None and interface_id == InterfaceID.NOTIFICATION:
                kiosk_run.receive_notification(data)
            if (kiosk_run is not None and interface_id == InterfaceID.CALL_NOTIFICATION
                    and data.get("o") == 1):
                observe_food_offer(data.get("s"))
            if (kiosk_run is not None and interface_id == KIOSK_GUIDE_INTERFACE
                    and (not story_mode or data.get("c") == 1 or str(data.get("id")) == str(FOOD_GUIDE_ID))):
                guide_event = kiosk_run.receive_guide(data)
                if guide_event:
                    tutorial_trace.append(clean(guide_event))
                if guide_event or (kiosk_run.guide_open and set(data) == {"o", "id"}
                                   and data["o"] == 1 and data["id"] == kiosk_run.guide_id):
                    names[interface_id] = "Подсказка у киоска"
            tracking = interaction_reply.active() and interface_id not in private_interfaces
            if tracking:
                interaction_reply.observe_json(interface_id, data, names.get(interface_id), clean,
                                               background=interface_id in background_interfaces)
            if kiosk_run is not None and interface_id == InterfaceID.SHOP_FOOD:
                kiosk_run.receive(data)
                if kiosk_run.open:
                    tutorial_walk_attempted = True
                    if tutorial_walk_state != "manual_stage":
                        tutorial_walk_state = "kiosk_menu_open"
                    rows = kiosk_run.rows
                    tutorial_trace.append("Киоск · " + (f"получено строк меню {len(rows)}" if rows is not None
                                           else "получено меню без списка блюд"))
                elif kiosk_run.closed:
                    tutorial_trace.append("Киоск · меню закрыто")
            if tutorial and interface_id == InterfaceID.DIALOG_MENU and data.get("c") == 1 and data.get("o") != 1:
                story_actions.shop_dialog_closed()
                last_dialog = api.GetDialog()
                if isinstance(last_dialog, dict):
                    story_actions.answered_dialog = dict(last_dialog)
            if ((interface_id == KIOSK_GUIDE_INTERFACE and interface_id in names)
                    or interface_id in (InterfaceID.QUEST_TASK, InterfaceID.CINEMATIC,
                                InterfaceID.DIALOG_MENU, InterfaceID.NPC_DIALOG,
                                InterfaceID.DIALOG_NPC)
                    or (tracking and interface_id in names)
                    or (tutorial and interface_id in (InterfaceID.SHOP_FOOD, InterfaceID.REWARD,
                                                      InterfaceID.NOTIFICATION, InterfaceID.CALL_NOTIFICATION,
                                                      InterfaceID.INVENTORY, InterfaceID.CASES,
                                                      getattr(InterfaceID, "DONATE_MENU", 22)))):
                payload = json.dumps(safe_interface_value(data), ensure_ascii=False, separators=(",", ":"))
                if len(payload) > 2400:
                    payload = payload[:2400] + " … [сокращено]"
                event = {"id": interface_id, "name": names[interface_id], "json": payload}
                if not interface_events or any(interface_events[-1][key] != value for key, value in event.items()):
                    event["time"] = time.strftime("%H:%M:%S", time.gmtime())
                    interface_events.append(event)
            # Preserve structural diagnostics for unrecognized interfaces separately.
            # Do not log arbitrary values: unknown payloads may contain private data.
            if tutorial and last_task_key and interface_id not in names:
                keys = [clean(key)[:40] for key in list(data)[:30]]
                flags = {key: data[key] for key in ("o", "c", "t")
                         if type(data.get(key)) in (int, bool) and data[key] in range(256)
                         and str(data[key]) != account["password"]}
                summary = {"stage": menus.stage if story_mode else None, "keys": keys, "flags": flags}
                event = {"id": interface_id, "name": "Неизвестный интерфейс (структура)",
                         "json": json.dumps(summary, ensure_ascii=False, separators=(",", ":"))}
                if not interaction_events or any(interaction_events[-1][key] != value for key, value in event.items()):
                    event["time"] = time.strftime("%H:%M:%S", time.gmtime())
                    interaction_events.append(event)
            if data.get("c") == 1 and data.get("o") != 1 and interface_id in names:
                if interface_id == InterfaceID.QUEST_TASK:
                    tutorial_quest_active = False
                    # Brief HUD closes precede both calls and the inventory.
                    # Keep the current quest until a new caption actually arrives.
                    if story_mode and menus.stage == "drive_shop":
                        menus.shop_quest(visible=False)
                    if not (slava_reg and last_task_key == APPROACH_TASK) and not (
                            story_mode and menus.stage in SHOP_STAGES.keys() | SHOP_EXITS | {
                            "medkit_use", "enter_style_car", "drive_style", "drive_fuel", "leave_fuel", "canister"}):
                        tutorial_task = None
                    if story_mode:
                        mine_adapter.enter(False)
                if interface_id == InterfaceID.NPC_DIALOG:
                    npc_keys.clear()
                    tutorial_npc = None
                screen.pop(names[interface_id], None)
                buttons.pop(names[interface_id], None)
            if interface_id not in names or interface_id in (InterfaceID.CINEMATIC, InterfaceID.DIALOG_MENU):
                values = strings(data)
                if values:
                    unknown_ui.append(f"Интерфейс {interface_id}: " + " | ".join(values)[:1800])

    def note(message):
        events.append(message)

    def record_failure(code, stage, reason):
        nonlocal network_failure, last_failure
        with lock:
            # PyRakBR may time out waiting for INIT_GAME after an explicit rejection.
            if network_failure == "connection_rejected" and code != "error":
                return
            network_failure = code
            last_failure = {"code": code, "stage": clean(stage), "reason": clean(reason)}
            note(f"{code}: {last_failure['stage']} — {last_failure['reason']}")

    @emitter.on("onSendRPC", key=RPC.CLIENT_JOIN, sync=True)
    def on_join_sent(api, rpc_id, payload):
        with lock:
            note("CLIENT_JOIN отправлен, ожидаю INIT_GAME")

    @emitter.on("onHandshakeFailed", sync=True)
    def on_handshake_failed(api, stage, reason, ip, port):
        if stage == "transport":
            code = "transport_error"
            if proxy:
                reason = "Ошибка транспорта при подключении через прокси"
        elif stage == "invalid_password":
            code = "connection_rejected"
        elif str(reason).lower().startswith("no "):
            code = "handshake_timeout"
        else:
            code = "connection_failed"
        record_failure(code, stage, reason)

    @emitter.on("onKick", sync=True)
    def on_kick(api, reason_code):
        reasons = {1: "Несовместимая версия", 2: "Ник уже подключён",
                   3: "Несовместимая версия мода", 4: "Нет свободных слотов"}
        code = "nickname_taken" if reason_code == 2 and mode == "auto" and not world_seen else "connection_rejected"
        record_failure(code, "CONNECTION_REJECTED",
                       f"{reason_code}: {reasons.get(reason_code, 'Неизвестный код отказа')}")

    @emitter.on("onServerTimeout", sync=True)
    def on_server_timeout(api, elapsed, timeout):
        record_failure("server_timeout", "receive", f"Нет пакетов {elapsed:.1f} с (лимит {timeout:.1f} с)")

    @emitter.on("onconnect", sync=True)
    def on_connected(api):
        nonlocal network_failure, last_failure, world_seen, arrival_interaction
        with lock:
            network_failure = last_failure = None
            world_seen = False
            arrival_interaction = None
            interaction_reply.reset()
            note("INIT_GAME получен: сетевое соединение установлено")

    @emitter.on("onReceiveJSON", key=InterfaceID.SPAWN_SELECT, sync=True)
    def on_spawn_menu(api, interface_id, data):
        nonlocal spawn_options, spawn_sent
        if not isinstance(data, dict):
            return
        with lock:
            if data.get("c") == 1:
                spawn_options = None
                note("Меню спавна закрыто сервером")
            elif isinstance(data.get("m"), list):
                if spawn_options != data["m"]:
                    spawn_sent = False
                spawn_options = data["m"]
                note("Получено меню выбора спавна")

    def reset_meeting():
        """Under lock, drop only the previous spawn's pending conversation."""
        nonlocal tutorial_walk_attempted, tutorial_walk_state, tutorial_last_point, tutorial_interaction_attempted
        nonlocal tutorial_npc, tutorial_npc_answered
        tutorial_npc = tutorial_npc_answered = tutorial_last_point = None
        npc_keys.clear()
        if tutorial_walk_state != "manual_stage":
            tutorial_walk_attempted = tutorial_interaction_attempted = False
            tutorial_walk_state = "waiting_checkpoint"

    @emitter.on("onSpawn", sync=True)
    def on_spawn(api):
        nonlocal spawn_queued, spawn_options, spawn_number, nearby_labels, next_label_scan, approach_after_scene
        nonlocal tutorial_walk_attempted, tutorial_walk_state, tutorial_last_point, tutorial_interaction_attempted
        nonlocal arrival_interaction, frozen
        with lock:
            # Some servers never emit OnFreeze for an already unlocked spawn.
            if story_mode and frozen is None:
                players = getattr(getattr(api, "session", None), "players", None)
                state = getattr(getattr(players, "bot", None), "frozen", None)
                if type(state) is bool:
                    frozen = state
            # An intro can arrive before the first spawn. Never carry it over to a respawn.
            if spawn_queued:
                approach_after_scene = False
            spawn_number += 1
            spawn_queued = True
            spawn_options = None
            arrival_interaction = None
            nearby_labels = []
            next_label_scan = 0.0
            if slava_reg and last_task_key in (None, APPROACH_TASK):
                reset_meeting()
            elif normalize(tutorial_task) == APPROACH_TASK:
                tutorial_walk_attempted = tutorial_interaction_attempted = False
                tutorial_walk_state = "waiting_checkpoint"
                tutorial_last_point = None
            note("Движок отправил RPC_SPAWN и запустил синхронизацию")

    @emitter.on("OnSetPosition", sync=True)
    def on_position(api, x, y, z):
        nonlocal server_position, spawn_number, next_label_scan
        nonlocal tutorial_walk_attempted, tutorial_interaction_attempted, tutorial_walk_state, tutorial_npc
        with lock:
            server_position = [x, y, z]
            # A transfer after the first conversation may have no second onSpawn.
            if story_mode and last_task_key in (None, APPROACH_TASK) and approach.transferred(server_position):
                spawn_number += 1
                nearby_labels.clear()
                next_label_scan = 0.0
                if slava_reg:
                    reset_meeting()
                else:
                    if tutorial_npc and (archive or tutorial_npc[:2] == tutorial_npc_answered):
                        tutorial_npc = None
                        npc_keys.clear()
                    if tutorial_walk_state != "manual_stage":
                        tutorial_walk_attempted = tutorial_interaction_attempted = False
                        tutorial_walk_state = "waiting_checkpoint"
                tutorial_trace.append("Смена спавна после вступления, определяю путь к Славе")
            note("Сервер прислал координаты")
        # Stopping a route can synchronously call on_move_end, which takes lock.
        if story_mode:
            position = world_point((x, y, z))
            drive.on_position(api, position)
            recording.on_transfer(api, position=position)

    @emitter.on("OnSetInterior", sync=True)
    def on_interior(api, interior_id):
        if story_mode:
            recording.on_transfer(api, interior=interior_id)

    @emitter.on("onRegistrationState", sync=True)
    def on_registration(api, state):
        with lock:
            note("Авторизация: " + str(state))

    @emitter.on("onCinematic", sync=True)
    def on_cinematic(api, name):
        nonlocal approach_after_scene, tutorial_seen
        with lock:
            if str(name).casefold().startswith("cin_ftue"):
                tutorial_seen = True
            # A later story scene must never redirect an active task to the spawn.
            approach_after_scene = last_task_key in (None, APPROACH_TASK)
            screen["Катсцена"] = clean(name) or "(без названия)"
            note("Запрошено закрытие катсцены")
            if tutorial:
                tutorial_trace.append("Катсцена · " + screen["Катсцена"][:100])

    @emitter.on("disconnect", sync=True)
    def on_disconnect(api):
        nonlocal spawn_options, spawn_queued, server_position, network_failure, last_failure
        nonlocal tutorial_seen, tutorial_quest_active, tutorial_skip_attempted, tutorial_skip_error
        nonlocal tutorial_confirmation_attempted, tutorial_confirmation_sent
        nonlocal approach_after_scene
        nonlocal tutorial_task, tutorial_walk_attempted, tutorial_walk_state
        nonlocal tutorial_interaction_attempted
        nonlocal tutorial_last_point, tutorial_npc, tutorial_npc_answered
        nonlocal frozen, checkpoint, inventory, character, control_result, players_view
        nonlocal race_checkpoint, nearby_labels, nearby_pickups, pickup_scan, next_label_scan, world_seen
        nonlocal story_disconnected, last_task_key, kiosk_run, slava_stand, arrival_interaction
        with lock:
            if post_quests is not None:
                post_quests.disconnect()
            kiosk_run = slava_stand = None
            interaction_reply.reset()
            arrival_interaction = None
            if story_mode:
                menus.enter(None)
                story_disconnected = True
                story_actions.disconnect()
                mine_adapter.disconnect()
                story_gps_feed.enter(None)
            world_seen = False
            last_task_key = None
            frozen = checkpoint = inventory = character = control_result = players_view = None
            race_checkpoint = None
            map_icons.clear()
            nearby_labels = []
            nearby_pickups = []
            pickup_scan = None
            next_label_scan = 0.0
            npc_keys.clear()
            approach_after_scene = False
            tutorial_seen = False
            tutorial_quest_active = False
            tutorial_skip_attempted = False
            tutorial_skip_error = False
            tutorial_confirmation_attempted = False
            tutorial_confirmation_sent = False
            tutorial_task = None
            tutorial_walk_attempted = False
            tutorial_interaction_attempted = False
            transport_diagnostics.clear()
            tutorial_walk_state = "waiting_checkpoint"
            tutorial_last_point = tutorial_npc = tutorial_npc_answered = None
            if network_failure is None and not (post_quests is not None and post_quests.completed):
                network_failure = "disconnected"
                last_failure = {"code": "disconnected", "stage": "receive",
                                "reason": "Получено уведомление сервера об отключении"}
            spawn_options = None
            spawn_queued = False
            server_position = None
            screen.clear()
            buttons.clear()
            textdraws.clear()
            recent_text.clear()
            unknown_ui.clear()
            note("Соединение закрыто")

    bot = None

    def stop(signum=None, frame=None):
        nonlocal stopping
        stopping = True
        if bot is not None and not bot.session._init_game_received.is_set():
            bot.session.connected = False

    if handle is not None:
        handle._register_stop_callback(stop)
    else:
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
    ignored_controls = ("scheduled_chat", *COMMANDS) if source_story else ("scheduled_chat",)

    def manual_control_pending():
        if handle is not None and handle.has_manual_control(ignored=ignored_controls):
            return True
        if not control_request.exists():
            return False
        try:
            action = json.loads(control_request.read_text()).get("action")
            return action not in ignored_controls
        except (OSError, ValueError, AttributeError):
            return True

    def update_approach(api, auth_state, manual):
        """Only a fresh spawn may move before a task. It cannot unlock story actions."""
        nonlocal tutorial_walk_attempted, tutorial_walk_state, next_label_scan, tutorial_interaction_attempted
        with lock:
            generation = spawn_number
            task_at_start = normalize(tutorial_task)
            first = task_at_start == APPROACH_TASK
            # The quest HUD may be hidden during a movie. A known path can
            # resume without it. Only the initial meeting allows a taskless response.
            intro = (spawn_queued and not task_at_start
                     and (approach_after_scene or (tutorial and last_task_key is None)))
            enabled = not story_disconnected and (first or intro)
            if story_mode and last_task_key is not None:
                enabled = enabled and story_started and story_guard.allowed
            # Retry a missing interaction window once. Never resubmit a choice,
            # and require a fresh label scan before another interaction.
            if (slava_reg and enabled and not manual and approach.arrived
                    and tutorial_walk_state == "interaction_requested" and not (tutorial_npc or npc_keys)
                    and not interaction_reply.active() and interaction_reply.request
                    and interaction_reply.snapshot()["state"] == "timeout"):
                if approach.interactions == 1:
                    nearby_labels.clear()
                    next_label_scan = 0.0
                    tutorial_interaction_attempted = False
                    tutorial_walk_state = "walk_started"
                    tutorial_trace.append("Дядя Слава · нет ответа, повторно проверяю место встречи")
                else:
                    tutorial_walk_state = "interaction_failed"
                    tutorial_trace.append("Дядя Слава · диалог не открылся после двух попыток")
            pause = None
            if (auth_state not in ("authenticated", "submitted") or spawn_options is not None
                    or not (spawn_queued or server_position is not None)
                    or (slava_reg and not api.session.sync.enabled)):
                pause = "Жду появления в игре"
            elif tutorial_walk_state == "npc_answered":
                pause = "Ответ отправлен, жду новое задание"
            elif tutorial_npc or npc_keys:
                pause = "Открыт диалог NPC"
            elif tutorial_interaction_attempted:
                pause = ("Ошибка взаимодействия" if tutorial_walk_state == "interaction_failed"
                         else "Взаимодействие отправлено, жду диалог")
            elif frozen is True:
                pause = "Управление заблокировано сервером"
            manual = manual or tutorial_walk_state == "manual_stage"
            icons, labels = (dict(map_icons), list(nearby_labels)) if slava_reg else ({}, [])
        # A separate cinematic close event is optional. Actual server freezes
        # and dialogs still pause the route until control returns.
        if enabled and not pause and not slava_dialog_allows_interaction(api.GetDialog()):
            pause = "Открыт диалог"

        # MoveToCoord and StopMoveToCoord can call on_move_end synchronously.
        arrived = approach.arrived
        live_goal = (slava_live_goal(icons, labels, api.getbotposition())
                     if slava_reg and enabled and not manual and not pause else None)
        line = approach.tick(api, spawn=generation, enabled=enabled, manual=manual, pause=pause,
                             live_goal=live_goal)
        with lock:
            if generation != spawn_number or task_at_start != normalize(tutorial_task):
                # The event thread has already reset the new stage's flags.
                return True
            if line:
                tutorial_trace.append(line)
            if approach.arrived and not arrived:
                nearby_labels.clear()
                next_label_scan = 0.0
            if (approach.route and tutorial_walk_state in
                    ("waiting_checkpoint", "walk_started", "walk_failed")):
                tutorial_walk_attempted = True
                if approach.failed:
                    tutorial_walk_state = "walk_failed"
                elif approach.manual:
                    tutorial_walk_state = "manual_stage"
                elif approach.move_id is not None or approach.arrived:
                    tutorial_walk_state = "walk_started"
        # A recorded route owns the entire approach, including gaps between
        # points. Otherwise keep the original checkpoint / map marker fallback.
        return enabled and not approach.allow_fallback

    def execute_control(api, auth_state):
        nonlocal control_result, players_view, arrival_interaction, post_paused
        job = handle.pop_control() if handle is not None else None
        if job is None:
            if not control_request.exists():
                return
            # Claim atomically so that a halt queued during processing survives.
            claimed = control_request.with_suffix(".processing")
            try:
                control_request.replace(claimed)
                job = json.loads(claimed.read_text())
            except (OSError, ValueError):
                return
            finally:
                claimed.unlink(missing_ok=True)
        try:
            if time.time() - job["time"] > 15:
                raise ValueError("Запрос устарел")
            if auth_state not in ("authenticated", "submitted"):
                raise ValueError("Авторизация ещё не завершена")
            action = job["action"]
            value = job.get("value")
            if post_quests is not None:
                # Manual controls retain priority after the intro handoff.
                # Keep automation paused until the existing resume control is
                # used, so a manual walk cannot be overwritten by a new route.
                if action == "tutorial_resume":
                    post_paused = False
                elif action != "scheduled_chat":
                    post_paused = True
            if post_quests is not None and action in (
                    "tutorial_pause", "tutorial_resume", "tutorial_pickup", "tutorial_interact"):
                if action == "tutorial_pause":
                    result = "Сюжет · постсюжетная цепочка на паузе"
                elif action == "tutorial_resume":
                    result = "Сюжет · постсюжетная цепочка продолжается"
                else:
                    result = "Сюжет · команда недоступна после вводного обучения"
            elif archive and action in COMMANDS:
                result = ("Сюжет · команда выполнена" if archive.command(action)
                          else "Сюжет · команда недоступна на текущем этапе")
            elif action in ("chat", "scheduled_chat"):
                if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 240:
                    raise ValueError("Некорректный текст")
                if story_mode and value.strip().casefold().split()[0] == "/stopq":
                    raise ValueError("Дядя Слава: пропуск обучения запрещён")
                if action == "scheduled_chat":
                    with lock:
                        confirmed = auth_state == "authenticated" or (auth_state == "submitted" and world_seen)
                    if not confirmed or value.lstrip().startswith("/"):
                        raise ValueError("Автотекст недоступен: нужен подтверждённый вход и обычный текст")
                api.sendchat(value)
                result = "Автотекст передан движку" if action == "scheduled_chat" else "Сообщение передано движку"
            elif action in ("walk", "walk_interact"):
                destination = world_point(value)
                if destination is None:
                    raise ValueError("Некорректные координаты")
                with lock:
                    blocked = frozen
                    arrival_interaction = None
                if blocked is True:
                    raise ValueError("Сервер заблокировал управление")
                if api.getbotsyncstate() != "onfoot":
                    raise ValueError("Персонаж не пешком")
                position = world_point(api.getbotposition())
                if action == "walk_interact" and position is not None and math.dist(position, destination) <= 0.5:
                    manual_interaction(api)
                    result = "Персонаж уже у точки, кнопка передана движку"
                else:
                    options = {"randomization": 0} if action == "walk_interact" else {}
                    movement_id = api.MoveToCoord(*destination, mode="walk", stop_on_dialog=True, **options)
                    result = f"Движение запущено: ID {movement_id}"
                    if action == "walk_interact":
                        if type(movement_id) is not int or movement_id <= 0:
                            raise ValueError("Движок не принял маршрут")
                        with lock:
                            arrival_interaction = {"movement": movement_id, "destination": destination, "ready": False}
                        result = "Движение запущено, после прибытия бот нажмёт взаимодействие"
            elif action == "halt":
                with lock:
                    arrival_interaction = None
                result = "Движение остановлено" if api.StopMoveToCoord() else "Нет активного движения"
            elif action in ("interact", "interact_pickup"):
                with lock:
                    arrival_interaction = None
                if action == "interact_pickup" and type(value) is not int:
                    raise ValueError("Нужен ID игровой точки")
                manual_interaction(api, value if action == "interact_pickup" else None)
                result = "Кнопка взаимодействия передана движку"
            elif action == "players":
                names = api.getallplayers()
                nearby = api.getplayers()
                with lock:
                    players_view = clean(f"Известно игроков: {len(names)}. В зоне стрима: {len(nearby)}.\n"
                                         + "\n".join(f"{pid}: {player.name}" for pid, player in list(nearby.items())[:30]))
                result = "Список игроков обновлён"
            elif action == "inventory":
                if not api.open_inventory():
                    raise ValueError("Инвентарь не запрошен")
                result = "Инвентарь запрошен; обновите просмотр"
            elif action == "npc":
                with lock:
                    offered = type(value) is int and value in npc_keys
                if not offered:
                    raise ValueError("NPC не предлагает эту кнопку")
                if story_mode:
                    with lock:
                        choices = tutorial_npc[2] if tutorial_npc else []
                        matches = [item for item in choices if isinstance(item, dict) and item.get("key") == value]
                    if len(matches) != 1 or not matches[0].get("text") or skip_label(matches[0]["text"]):
                        raise ValueError("Сюжет: запрещена кнопка пропуска или неподтверждённая кнопка")
                api.send_npc_dialog_response(value)
                result = "Ответ NPC передан движку"
            elif action == "textdraw":
                with lock:
                    offered = type(value) is int and value in textdraws and textdraws[value][1]
                if not offered:
                    raise ValueError("TextDraw не доступен для выбора")
                if story_mode:
                    with lock:
                        label = textdraws.get(value, ("", False))[0]
                    if not label or skip_label(label):
                        raise ValueError("Сюжет: запрещена кнопка пропуска или кнопка без текста")
                api.sendClickTextdraw(value)
                result = "Нажатие передано движку"
            elif action == "dialog":
                dialog = api.GetDialog()
                if not dialog or dialog.get("dialog_id") in (None, -1, 65535) or dialog.get("dialog_id") != job.get("dialog_id") or dialog.get("updated_at") != job.get("dialog_updated"):
                    raise ValueError("Диалог изменился или закрыт")
                style = dialog.get("dialog_style")
                if story_mode and any(skip_label(dialog.get(field)) for field in
                                      ("dialog_title", "dialog_button1", "dialog_button2", "dialog_info")):
                    raise ValueError("Сюжет: запрещён ответ на диалог пропуска")
                if value == -1:
                    sent = api.SendDialogResponse(r=0, i="")
                elif style in (2, 4, 5) and type(value) is int and value >= 0:
                    if (story_mode and menus.stage == "repair_buy"
                            and dialog_choice("repair_buy", dialog) == {"r": 1, "l": value}):
                        menus.before_repair_purchase()
                    sent = api.SendDialogResponse(r=1, l=value)
                elif style == 0 and value == 0:
                    sent = api.SendDialogResponse(r=1, i="")
                else:
                    raise ValueError("Этот тип ответа не поддержан")
                if tutorial and sent:
                    if story_mode and menus.stage == "repair_buy":
                        story_actions.shop_dialog_closed(manual_dialog=dialog, row=value)
                    else:
                        story_actions.shop_dialog_closed()
                    story_actions.answered_dialog = dict(dialog)
                result = "Ответ диалогу передан движку" if sent else "Ответ не отправлен"
            else:
                raise ValueError("Неизвестное действие")
        except Exception as exc:
            result = "Действие не выполнено: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        with lock:
            control_result = clean(result)
            note(control_result)

    def press_on_arrival(api, auth_state):
        nonlocal arrival_interaction, control_result
        with lock:
            arrival = arrival_interaction
            if arrival is None or not arrival["ready"]:
                return
            arrival_interaction = None
        try:
            position = world_point(api.getbotposition())
            if (auth_state not in ("authenticated", "submitted") or position is None
                    or api.getbotsyncstate() != "onfoot" or math.dist(position, arrival["destination"]) > 1):
                raise ValueError("Персонаж уже отошёл от указанной точки")
            manual_interaction(api)
            result = "Персонаж прибыл, кнопка передана движку"
        except Exception as exc:
            result = "Действие не выполнено: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        with lock:
            control_result = clean(result)
            note(control_result)

    last_report = None
    last_state = None
    last_progress = None
    last_snapshot_at = 0.0
    state_path = status.with_name("state.json")

    def report(state):
        nonlocal last_report, last_state, last_snapshot_at, world_seen, last_progress
        now = time.monotonic()
        approach_status = approach.status
        with lock:
            meeting_task = (APPROACH_TASK if slava_reg and spawn_queued and last_task_key is None
                            else tutorial_task)
            if approach.ready:
                prefix = approach.prefix
                if tutorial_npc:
                    approach_status = prefix + "Открыт диалог NPC"
                elif not tutorial:
                    approach_status = prefix + "У Дяди Славы · диалог вручную"
                elif tutorial_interaction_attempted:
                    approach_status = prefix + ("Ошибка взаимодействия" if tutorial_walk_state == "interaction_failed"
                                                else "Взаимодействие отправлено, жду диалог")
                elif not meeting_task:
                    approach_status = prefix + "У точки Дяди Славы, жду задание"
                elif frozen is not False:
                    approach_status = prefix + "У точки Дяди Славы, жду разрешения на управление"
                elif not slava_interaction_ready(meeting_task, map_icons, nearby_labels,
                                                  (character or {}).get("position"), approach.goal):
                    approach_status = prefix + "У точки Дяди Славы, жду именную надпись NPC"
            spawned_here = spawn_queued and (approach.route or
                (story_mode and world_point((character or {}).get("position")) is not None))
            if (state in ("authenticated", "submitted") and
                    ((tutorial_task and server_position is not None) or spawned_here)):
                world_seen = True
            in_world = state in ("authenticated", "submitted") and world_seen
            if last_task_key and last_task_key != APPROACH_TASK:
                approach_status = None
            post_snapshot = post_quests.snapshot() if post_quests is not None else None
            initial_reward = archive.verified_reward() if archive else None
            # SLAVA REG is terminal at the verified intro reward: there is no
            # bank/post-story trip for existing accounts.  New accounts keep
            # the full post-story chain as their only completion signal.
            reg_completed = bool(slava_reg and (initial_reward is not None
                                                or (story_guard is not None and story_guard.completed)))
            full_completed = bool(post_snapshot and post_snapshot.get("completed")) or reg_completed
            full_failed = bool(post_snapshot and post_snapshot.get("failed"))
            action_status = ((approach_status or story_actions.status) if story_mode else
                             story_actions.status if kiosk_run is not None else None)
            if kiosk_run is not None and story_actions.stage != "kiosk":
                action_status = kiosk_run.status
            if reg_completed:
                action_status = "Сюжет пройден · получено 20 000 ₽"
            elif post_snapshot is not None:
                action_status = post_snapshot.get("status")
            elif archive and (archive.state["stage"] > 1 or archive.state["paused"]):
                action_status = archive.status
            elif story_mode and story_guard.completed:
                action_status = "Игра подтвердила завершение стартового обучения"
            kiosk_summary = kiosk_run.describe() if kiosk_run is not None else None
            last_interaction = interaction_reply.snapshot()
            story_progress = archive.progress() if archive else story_guard.snapshot()
            if initial_reward and post_snapshot is None:
                # The intro reward is not the end of the requested chain.
                story_progress = dict(story_progress)
                story_progress["completed"] = False
                story_progress["next_task"] = "Постсюжетные задания"
            if post_snapshot is not None:
                story_progress = dict(post_snapshot)
                story_progress.update({
                    "stage": 30, "total": 30, "stage_id": post_snapshot.get("step"),
                    "next_task": post_snapshot.get("goal"),
                    "completed": full_completed,
                    "blocked": post_snapshot.get("error") if full_failed else None,
                    "allowed": not full_completed and not full_failed,
                })
            route = archive.snapshot() if archive else recording.snapshot((character or {}).get("position"))
            if slava_reg and approach_status and not route:
                route = approach.snapshot((character or {}).get("position"))
            progress = (approach_status, action_status, tutorial_task, kiosk_summary, last_interaction,
                        control_result, story_progress, route)
        summary = (state, in_world)
        changed = summary != last_state
        if changed:
            state_tmp = state_path.with_suffix(".tmp")
            state_tmp.write_text(json.dumps({"state": state, "in_world": in_world}, separators=(",", ":")))
            state_tmp.replace(state_path)
            last_state = summary
        elif progress == last_progress and now - last_snapshot_at < 3.0:
            return
        last_progress = progress
        last_snapshot_at = now
        tmp = status.with_suffix(".tmp")
        with lock:
            details = {"state": state, "in_world": in_world,
                       "failure": last_failure, "spawn_options": spawn_options,
                       "tutorial_task": tutorial_task if tutorial or normalize(tutorial_task) == APPROACH_TASK else None,
                       "story_progress": story_progress,
                       "story_chain": post_snapshot if post_snapshot is not None else (
                           {"completed": True, "step": "intro_reward", "status": action_status,
                            "amount": 20_000} if reg_completed else None),
                       "story_chain_completed": full_completed,
                       "story_completed": full_completed,
                       "story_source": bool(archive),
                       # For new accounts the intro reward is only diagnostics
                       # until the post-story chain completes.  For SLAVA REG
                       # it is the terminal signal published above.
                       "story_initial_reward": initial_reward,
                       "story_reward": initial_reward if full_completed else None,
                       "spawn_approach": approach_status,
                       "story_action_status": action_status,
                       "story_medkit": (story_actions.medkit.describe()
                                        if story_mode and story_actions.medkit else None),
                       "story_engine": (transport.engine_error or transport.engine_status) if story_mode else None,
                       "story_shop": shop_visit.snapshot() if shop_visit else None,
                       "story_route": (route or drive.snapshot((character or {}).get("position"))) if story_mode else None,
                       "story_kiosk": kiosk_summary,
                       "kiosk_version": 4 if kiosk_v4 else None,
                       "kiosk_target": kiosk_run.target_status if kiosk_run is not None else None,
                       "kiosk_guide": ({"id": kiosk_run.guide_id, "sent": kiosk_run.guide_close_sent,
                                        "mode": "Дядя Слава" if story_mode else "Авто",
                                        "button": "food_hint_draw" in story_actions.sent,
                                        "bound": bool(kiosk_run.guide_position),
                                        "confirmed": kiosk_run.guide_close_confirmed}
                                       if kiosk_run is not None and kiosk_run.guide_id is not None else None),
                       "last_interaction": last_interaction,
                       "kiosk_menu_events": ([kiosk_run.menu_packets, kiosk_run.menu_events]
                                             if kiosk_run is not None else None),
                       "story_gps": story_gps_feed.snapshot() if story_mode else None,
                       "tutorial_trace": list(tutorial_trace) if tutorial else [],
                       "tutorial_transport": transport_diagnostics.snapshot() if tutorial else None,
                       "tutorial_interaction_check": slava_interaction_diagnostics(
                           meeting_task, character, map_icons, nearby_labels, frozen, tutorial_walk_state,
                           tutorial_interaction_attempted, bool(npc_keys or tutorial_npc), approach
                       ) if tutorial else None,
                       "tutorial": ("completed" if full_completed else
                                    "failed" if full_failed else
                                    "running" if post_snapshot is not None or initial_reward else
                                    "completed" if story_progress["completed"] else
                                    "failed" if story_progress["blocked"] else
                                    "manual_stage" if tutorial_walk_state == "manual_stage" else
                                    "waiting_quest" if not tutorial_task else "running"),
                       "tutorial_stage": story_progress["stage"],
                       "story_paused": (post_paused if post_snapshot is not None
                                        else bool(archive and archive.state["paused"])),
                       "route_progress": (dict(name=tutorial_task or "Маршрут",
                                               point=route["index"], total=route["total"])
                                          if route else None),
                       "spawn_queued": spawn_queued, "position": server_position,
                       "events": list(events),
                       "character": character, "frozen": frozen, "checkpoint": checkpoint,
                       "race_checkpoint": race_checkpoint, "map_icons": dict(list(map_icons.items())[:30]),
                       "nearby_labels": nearby_labels, "nearby_pickups": nearby_pickups,
                       "pickup_scan": pickup_scan,
                       "inventory": inventory, "players_view": players_view, "control_result": control_result,
                       "interface_events": list(interface_events),
                       "interaction_events": list(interaction_events),
                       "unknown_rpcs": list(unknown_rpcs.values()),
                       "screen_text": [f"{key}: {value}" for key, value in screen.items() if value]
                           + [f"TextDraw {key}: {value[0]}" for key, value in list(textdraws.items())[:100] if value[0]]
                           + list(recent_text) + list(unknown_ui),
                       "screen_buttons": [f"{key}: {label}" for key, labels in buttons.items() for label in labels]
                           + [f"TextDraw {key}: {value[0] or '(без названия)'}" for key, value in list(textdraws.items())[:100] if value[1]]
                           + [f"Спавн: {item}" for item in (spawn_options or [])[:50] if type(item) is int]}
        payload = json.dumps(details, ensure_ascii=False, separators=(",", ":"))
        if payload == last_report:
            return
        tmp.write_text(payload)
        tmp.replace(status)
        last_report = payload

    try:
        note(f"PyRakBR {engine.name[-40:-32]} · подключение к серверу")
        report("connecting")
        try:
            scheduler = StorySync() if source_story else PlayerSyncScheduler()
            bot = HeadlessBot(
                account["ip"], account["port"], account["nick"],
                sync_scheduler=scheduler, fps=50,
                proxy_address=proxy,
                json_ui=JsonUIConfig(console_output=False, auto_close_cinematic=not source_story),
                registration=RegistrationConfig(
                    enabled=True, auto_login=(mode == "existing"), password=account["password"]
                ),
                local_emitter=emitter,
                need_world_sync=True,
            )
        except Exception:
            if not proxy:
                raise
            record_failure("transport_error", "proxy", "Не удалось настроить SOCKS5-прокси с UDP")
            report("transport_error")
            return 1
        configure_client_join(bot.session)
        if source_story:
            archive = SourceStory(bot.api, transport, recording, story_actions,
                                  lambda text: tutorial_trace.append(clean(text)))
            scheduler.driver = archive
            tutorial_trace.append("Дядя Слава · 30 этапов, 8 маршрутов, скорость ×1,25")
        if tutorial:
            configure_guide_delivery()
            transport_diagnostics.attach(bot.session.protocol, {
                PacketBuilder.rpc_build("picked_up_interact", CONTEXT_INTERACTION): "interaction",
                build_json_packet(InterfaceID.CINEMATIC, {"t": 1}): "cinematic_stop",
                build_json_packet(KIOSK_GUIDE_INTERFACE, {"c": 1}): "kiosk_guide_87",
            })
        original_handle = bot.session.registration.handle

        def handle_auth(packet):
            nonlocal auth_block
            if packet.get("interface_id") == InterfaceID.AUTH:
                payload = packet.get("json")
                if isinstance(payload, dict):
                    if mode == "existing" and (
                        (payload.get("o") == 1 and payload.get("r") == 0)
                        or (payload.get("t") == 3 and bot.session.registration.status()["pending"] == "login")
                    ):
                        auth_block = "registration_required"
                        return
                    if mode == "auto" and payload.get("o") == 1 and payload.get("r") == 1:
                        auth_block = "nickname_taken"
                        return
            if auth_block is None:
                original_handle(packet)

        bot.session.registration.handle = handle_auth
        if stopping:
            report("stopped")
            return 0
        connected = bot.api.connect()
        if not connected:
            if not (bot.session.is_reconnecting() or bot.session.is_handshake_recovery_pending()):
                report(network_failure or "connection_failed")
                return 1
        while not stopping:
            if story_disconnected:
                if post_quests is not None and post_quests.completed:
                    report("stopped")
                    return 0
                report(network_failure or "closed")
                return 1
            if auth_block is not None:
                report(auth_block)
                return 1
            if bot.session.is_reconnecting():
                if story_mode and story_started:
                    if post_quests is not None and post_quests.completed:
                        report("stopped")
                        return 0
                    report("closed")
                    return 1
                report("connecting")
            elif network_failure is not None:
                if post_quests is not None and post_quests.completed:
                    report("stopped")
                    return 0
                report(network_failure)
                return 1
            elif bot.api.is_connected():
                spawn_id = handle.pop_spawn() if handle is not None else None
                if spawn_id is None and request.exists():
                    try:
                        spawn_id = json.loads(request.read_text())["id"]
                    finally:
                        request.unlink(missing_ok=True)
                if spawn_id is not None:
                    with lock:
                        offered = spawn_options is not None and any(
                            type(item) is int and item == spawn_id for item in spawn_options
                        )
                    if offered:
                        spawn_sent = True
                        sent = bot.api.select_spawn(spawn_id)
                        with lock:
                            note(f"Выбор спавна {spawn_id}: " + ("поставлен в очередь" if sent else "не отправлен"))
                    else:
                        with lock:
                            note("Выбор спавна отклонён: ID не подтверждён меню")
                auth_state = bot.session.registration.status()["state"]
                if auth_state in ("authenticated", "submitted") and world_seen:
                    with lock:
                        server_queue = False
                        server_queue_text = None
                if story_mode and not spawn_sent and auth_state in ("authenticated", "submitted"):
                    with lock:
                        option = (station_spawn_choice(spawn_options) if slava_reg else
                                  next((v for v in (spawn_options or []) if type(v) is int and v >= 0), None))
                    if option is not None:
                        spawn_sent = True
                        try:
                            bot.api.select_spawn(option)
                            note(f"Дядя Слава · запрошен спавн {option}")
                        except Exception as exc:
                            note("Дядя Слава · не удалось выбрать спавн " + type(exc).__name__)
                with lock:
                    send_stopq = (mode == "auto" and not tutorial and tutorial_quest_active
                                  and not tutorial_skip_attempted
                                  and auth_state in ("submitted", "authenticated"))
                    if send_stopq:
                        tutorial_skip_attempted = True
                if send_stopq:
                    try:
                        bot.api.sendchat("/stopq")
                        with lock:
                            note("Пролог: команда /stopq передана движку; результат не подтверждён")
                    except Exception as exc:
                        with lock:
                            tutorial_skip_error = True
                            note("Пролог: ошибка отправки /stopq (" + type(exc).__name__ + ")")
                if (mode == "auto" and not tutorial and tutorial_skip_attempted and not tutorial_skip_error
                        and not tutorial_confirmation_attempted
                        and auth_state in ("submitted", "authenticated")):
                    dialog = bot.api.GetDialog()
                    if is_tutorial_confirmation(dialog):
                        tutorial_confirmation_attempted = True
                        try:
                            tutorial_confirmation_sent = bool(bot.api.SendDialogResponse(r=1, i=""))
                            with lock:
                                note("Пролог: подтверждение «Прекратить» передано движку"
                                     if tutorial_confirmation_sent else "Пролог: подтверждение не отправлено")
                        except Exception as exc:
                            with lock:
                                note("Пролог: ошибка подтверждения (" + type(exc).__name__ + ")")
                manual = manual_control_pending()
                # A guide may cover a dialog or freeze the player. Answer it before
                # the normal movement/dialog gates, without holding the callback lock.
                prompt = None
                if (story_mode and not archive and story_started and world_seen and story_guard.allowed
                        and not story_disconnected and bot.session.connected and not manual
                        and tutorial_walk_state != "manual_stage" and auth_state in ("authenticated", "submitted")):
                    with lock:
                        prompt = menus.next_prompt(bot.api.getbotinterior(), frozen=frozen)
                        if (prompt and prompt.kind == "call" and menus.stage in ("enter_second_car", "drive_arzamas")
                                and not transport.driving_assigned(bot.api)):
                            prompt = None
                        if prompt:
                            menus.start_prompt(prompt)
                    if prompt and menus.prompts.get(prompt.kind) is prompt:
                        ok = False
                        try:
                            if prompt.kind == "call" and menus.stage == "drive_shop":
                                drive.stop(bot.api)
                            ok = prompt.send(bot.api) is not False
                            if ok:
                                with lock:
                                    menus.sent_prompt(prompt)
                            line = prompt.label + (" · отправлено" if ok else " · отклонено")
                        except Exception as exc:
                            line = prompt.label + " · ошибка " + type(exc).__name__
                        with lock:
                            if not ok:
                                menus.failed_prompt(prompt, line)
                            tutorial_trace.append(line)
                            story_actions.status = line
                            if shop_visit and (menus.stage in SHOP_STAGES or menus.stage in SHOP_EXITS
                                               or menus.stage == "medkit_use"):
                                shop_visit.note(line)
                waiting_guide = story_mode and menus.shop_guide_pending
                modal = waiting_guide or (prompt is not None and prompt.kind in ("guide", "call"))
                # Do not run two action schedulers on the same bot session.
                # Once the intro reward exists, the post controller is the only
                # owner of movement, dialogs and local commands.
                if post_quests is not None:
                    # The post branch continues past the intro-only scheduler
                    # below, so process manual controls here as well.  They
                    # set post_paused and cannot be overwritten by auto-route.
                    execute_control(bot.api, auth_state)
                    press_on_arrival(bot.api, auth_state)
                    ready = (bot.session.connected and not story_disconnected and not manual
                             and not post_paused and auth_state in ("authenticated", "submitted"))
                    tick_post_quests(bot.api, ready=ready)
                    if post_quests.failed:
                        report(auth_state)
                        return 1
                    if post_quests.completed:
                        now = time.monotonic()
                        if not post_finishing:
                            post_finishing = True
                            post_exit_started = now
                            # Ask the server to close the session first.  The
                            # local socket is closed as a fallback below; the
                            # worker must never wait on its own process handle.
                            try:
                                bot.api.sendchat("/exit")
                            except Exception:
                                pass
                        elif now - post_exit_started >= 3.0:
                            try:
                                bot.api.disconnect()
                            except Exception:
                                pass
                            stopping = True
                            report("stopped")
                            return 0
                    # Skip every intro-only action in the rest of this loop.
                    # report() publishes the post controller's chain status;
                    # the next account is released by main.py only after the
                    # actual process exit, not after this confirmation.
                    report(auth_state)
                    if handle is None:
                        time.sleep(0.05)
                    else:
                        handle.wait_loop(0.05)
                    continue
                elif archive:
                    if slava_reg and approach.route and last_task_key not in (None, APPROACH_TASK):
                        # Relinquish this route before the kiosk starts its own walk.
                        approach.tick(bot.api, spawn=spawn_number, enabled=False)
                    elif archive.state["paused"]:
                        approach.tick(bot.api, spawn=spawn_number, enabled=True, pause="Пауза сюжета")

                    archive.status = archive.tick(
                        ready=(bot.session.connected and not story_disconnected and not manual
                               and tutorial_walk_state != "manual_stage"
                               and auth_state in ("authenticated", "submitted")),
                        frozen=frozen, kiosk=kiosk_run, icons=dict(map_icons), labels=list(nearby_labels),
                        checkpoint=checkpoint, npc=bool(tutorial_npc or npc_keys))
                    modal = archive.state["paused"] or archive.state["stage"] > 1
                routed = tutorial and not modal and update_approach(bot.api, auth_state, manual)
                drive_busy = video_busy = at_recorded_stop = can_move = walking_back = False
                trip_status = door_target = None
                if story_mode and not archive:
                    with lock:
                        video_stage = menus.stage if story_started and story_guard.allowed and world_seen else None
                        shop_goal = shop_marker(story_gps_feed) if video_stage == "drive_shop" else None
                        parking_goal = (garage_marker(story_gps_feed.icons) if video_stage == "drive_style"
                                        else shop_parking(story_gps_feed) if video_stage == "drive_shop" else None)
                        drive_icons = dict(story_gps_feed.icons)
                        road_checkpoint = story_gps_feed.road_checkpoint()
                        ride_offer = menus.ride_offer
                        video_ready = (video_stage is not None and not story_disconnected and bot.session.connected and not manual
                                       and not waiting_guide and not (prompt and prompt.kind == "guide")
                                       and tutorial_walk_state != "manual_stage" and frozen is False
                                       and not (tutorial_npc or npc_keys or menus.menu or spawn_options is not None)
                                       and auth_state in ("authenticated", "submitted"))
                    try:
                        # Both stop and start may emit callbacks. Never hold the worker lock here.
                        video_ready = (video_ready and not story_actions.pending_dialog(bot.api.GetDialog())
                                       and not manual_control_pending() and video_stage == menus.stage)
                        # The exit caption stays hidden through Slava's three lines.
                        # Hand the walk to the car controller only after answering outside.
                        walking_back = (video_stage == "exit_shop" and menus.walk_to_car_at is not None
                                        and not menus.shop_error and bot.api.getbotinterior() == 0
                                        and bot.api.getbotsyncstate() == "onfoot")
                        if not video_ready or (video_stage not in BOARDING and not walking_back):
                            transport.stop_return(bot.api)
                        route_stage = None if walking_back else video_stage
                        if waiting_guide:
                            story_actions.status = menus.shop_error or "Жду закрытия сюжетной подсказки"
                        if video_stage:
                            trip_status = menus.trip_wait()
                        if video_stage in ("leave_fuel", "canister") and not trip_status:
                            on_foot = bot.api.getbotsyncstate() == "onfoot"
                            trip_status = menus.station.wait(video_stage, on_foot, time.monotonic())
                            if video_stage == "canister" and not trip_status:
                                if "dialog" in story_actions.sent_by_stage.get("canister", ()):
                                    trip_status = "АЗС · жду задание войти в магазин 24/7"
                                elif on_foot:
                                    pump = canister_pickup(bot.api)
                                    if pump:
                                        door_target = pump[1]
                                elif "leave_car" in story_actions.sent_by_stage.get("leave_fuel", ()):
                                    trip_status = "АЗС · жду подтверждения выхода из машины"
                                else:
                                    trip_status = menus.station.parking_wait(bot.api, time.monotonic())
                        if story_actions.medkit is not None:
                            medkit = story_actions.medkit
                            medkit.observe(bot.api, video_stage, menus.medkit_notice)
                            # The game dismisses the inventory on use. Only the
                            # recovery timer still applies to the walk out.
                            if video_stage == "exit_shop" and not trip_status and bot.api.getbotinterior() == 1:
                                remaining = medkit.recovery_remaining()
                                if remaining:
                                    trip_status = f"24/7 · жду окончания лечения, осталось {remaining:.1f} с"
                        if video_stage == "drive_fuel" and (menus.menu is not None or menus.station.offer):
                            trip_status = "АЗС · меню открылось, жду задания заправить автомобиль"
                        if video_ready and not trip_status:
                            trip_status = transport.first_engine(bot.api, video_stage)
                            if (video_stage in ("drive_shop", "medkit_buy") and transport.left_at is not None
                                    and bot.api.getbotsyncstate() == "onfoot" and bot.api.getbotinterior() == 0
                                    and time.monotonic() - transport.left_at < 1):
                                trip_status = "24/7 · жду окончания выхода из машины"
                            if (video_stage in SHOP_EXITS and bot.api.getbotsyncstate() == "onfoot"
                                    and bot.api.getbotinterior() == 1):
                                exit_point = shop_object(bot.api, leaving=True)
                                if exit_point:
                                    door_target = exit_point[1]
                                elif video_stage == "exit_shop":
                                    trip_status = "24/7 · жду единственную активную точку выхода"
                            if video_stage in SHOP_STAGES and bot.api.getbotsyncstate() == "onfoot" and not trip_status:
                                entrance = SHOP_STAGES[video_stage]
                                shop_pos = world_point(bot.api.getbotposition())
                                if shop_visit is None or shop_visit.entrance != entrance:
                                    shop_visit = ShopVisit(entrance)
                                trip_status = shop_visit.prepare(bot.api, video_stage, shop_pos,
                                                                 goal=shop_goal, route=recording)
                                if not shop_visit.inside:
                                    # The task may change to "buy" before the position update.
                                    route_stage = entrance
                                    door_target = shop_visit.door
                        if video_stage == "drive_style":
                            if menus.garage.arrived:
                                trip_status = "Стайлинг · жду меню гаража"
                            elif bot.api.getbotinterior() != 0:
                                trip_status = "Стайлинг · жду выхода из интерьера"
                            elif bot.api.getbotsyncstate() == "onfoot" and transport.parked:
                                # The destination may replace the boarding task before driver sync.
                                route_stage = None
                            elif not transport.driving_assigned(bot.api):
                                trip_status = "Стайлинг · жду водителя той же машины вне интерьера"
                        if video_ready and video_stage == "uniform":
                            source = mine_adapter.bind(bot.api) if mine_adapter.matches(bot.api) else bot.api
                            get_state = getattr(source, "get_story_mine_state", None)
                            mine_state = get_state() if callable(get_state) else None
                            if isinstance(mine_state, dict) and mine_state.get("phase") in ("timing", "digging", "success", "failed"):
                                video_ready = False
                        if video_ready and video_stage == "drive_style":
                            get_style = getattr(bot.api, "get_story_styling_menu", None)
                            style = get_style() if callable(get_style) else None
                            if isinstance(style, dict) and style.get("open") is True:
                                video_ready = False
                        can_move = video_ready and not trip_status and video_stage == menus.stage
                        # A single controller owns the car, including short live checkpoints.
                        # Drop its movement before handing the player back to the walking route.
                        driver = transport.driving_assigned(bot.api)
                        if driver:
                            recording.stop(bot.api)

                        def current_drive():
                            return (menus.stage == video_stage and story_guard.allowed and bot.session.connected
                                    and not story_disconnected and frozen is False and not manual_control_pending()
                                    and not (tutorial_npc or npc_keys or menus.menu or menus.shop_guide_pending)
                                    and not story_actions.pending_dialog(bot.api.GetDialog())
                                    and menus.ride_offer is ride_offer and transport.driving_assigned(bot.api))

                        awaiting_hud = (video_ready and video_stage == "drive_shop" and menus.awaiting_shop_hud
                                        and not menus.shop_error and not menus.shop_call_wait)
                        drive_busy = drive.tick(
                            bot.api, video_stage, can_move or awaiting_hud, driver, answered=menus.slava_answered,
                            departing=menus.departing,
                            awaiting_hud=awaiting_hud,
                            parking=parking_goal, icons=drive_icons, checkpoint=road_checkpoint,
                            offer=ride_offer, current=current_drive)
                        if not can_move or not driver or bot.api.getbottargetposition() is not None:
                            transport.stopped = None
                        video_busy = recording.tick(
                            bot.api, route_stage, can_move and not drive_busy,
                            hired="dialog" in story_actions.sent_by_stage.get("uniform", set()),
                            door_target=door_target) or drive_busy
                        if (video_stage in SHOP_STAGES and door_target and not video_busy
                                and not trip_status and video_ready):
                            pos = world_point(bot.api.getbotposition())
                            if pos:
                                trip_status = f"24/7 · вне пути ко входу, до двери {math.dist(pos, door_target):.1f} м"
                        video_busy = video_busy or bool(trip_status)
                    except Exception as exc:
                        video_busy = True
                        owner = drive if video_stage in DRIVE_TASKS and bot.api.getbotsyncstate() != "onfoot" else recording
                        owner.fail(bot.api, "ошибка движения " + type(exc).__name__)
                        trip_status = owner.status
                if tutorial and manual:
                    # Manual control takes priority for this stage; no automatic retry.
                    with lock:
                        if tutorial_task or kiosk_run is not None:
                            tutorial_walk_attempted = True
                            tutorial_walk_state = "manual_stage"
                            if tutorial_npc is not None:
                                tutorial_npc_answered = (tutorial_npc[0], tutorial_npc[1])
                elif (tutorial and not modal
                      and not story_disconnected and bot.session.connected
                      and (not story_mode or (story_started and world_seen and story_guard.allowed)
                           or (spawn_queued and last_task_key is None and not story_started))
                      and auth_state in ("authenticated", "submitted")):
                    with lock:
                        npc = tutorial_npc
                        intro = not story_started and spawn_queued and last_task_key is None
                        task = tutorial_task
                        signature = (npc[0], npc[1]) if npc else None
                        key = npc_answer(task, npc[0], npc[2], slava_reg=slava_reg) if tutorial and npc else None
                        if key is None and story_mode and npc:
                            key = foreman_answer(story_guard.snapshot()["stage_id"], npc)
                        respond = ((not archive or archive.state["stage"] == 0
                                    or (slava_reg and archive.state["stage"] == 1 and last_task_key == APPROACH_TASK))
                                   and key is not None and key in npc_keys and signature != tutorial_npc_answered
                                   and tutorial_walk_state != "manual_stage")
                        if respond:
                            tutorial_npc_answered = signature
                            tutorial_walk_attempted = True
                            tutorial_walk_state = "npc_answered"
                        point = None
                        source = "Checkpoint"
                        standing_position = world_point(bot.api.getbotposition())
                        at_recorded_stop = (story_mode and recording.finish == "handoff"
                                            and recording.goal is not None and not recording.transferred
                                            and standing_position is not None
                                            and math.dist(standing_position, recording.goal) <= 0.45)
                        return_goal = (recording.goal if at_recorded_stop and recording.key in
                                       ("return_first.walk", "return_final.walk") else slava_stand)
                        if (not routed and not video_busy and not at_recorded_stop and kiosk_run is None
                                and not tutorial_walk_attempted and not npc_keys and not npc
                                and (not tutorial or not story_actions.pending_dialog(bot.api.GetDialog()))
                                and not (story_mode and (menus.stage == "parking" or menus.stage in ITEM_TASKS or menus.stage in BOARDING))
                                and not (story_mode and (menus.stage in BUY_TASKS or menus.stage in SHOP_EXITS))
                                and not (story_mode and story_guard.snapshot()["stage_id"] == "uniform"
                                         and "dialog" in story_actions.sent_by_stage.get("uniform", set()))):
                            position = bot.api.getbotposition()
                            sync = bot.api.getbotsyncstate()
                            use_checkpoint = tutorial and not (story_mode and normalize(task) in SLAVA_TASKS)
                            if use_checkpoint and checkpoint is not None:
                                point = walk_target(task, checkpoint, position, sync, frozen)
                            else:
                                point = slava_map_target(task, map_icons, nearby_labels, position, sync, frozen)
                                source = "MapIcon + 3D label"
                                if (point is None and normalize(task) == "вернуться к дяде славе"
                                        and slava_stand is not None):
                                    point = walk_target(task, slava_stand, position, sync, frozen)
                                    source = "Место первого разговора"
                        if point == tutorial_last_point:
                            point = None
                        interact = (tutorial and not video_busy and not respond and not npc_keys and not npc
                                    and tutorial_walk_state in ("waiting_checkpoint", "walk_started")
                                    and (not routed or approach.ready)
                                    and frozen is False
                                    and bot.api.getbotsyncstate() == "onfoot"
                                    and bot.api.getbottargetposition() is None
                                    and not tutorial_interaction_attempted
                                    and not story_actions.pending_dialog(bot.api.GetDialog())
                                    and (not intro or approach.ready)
                                    and slava_interaction_ready(APPROACH_TASK if intro else task, map_icons, nearby_labels,
                                                                bot.api.getbotposition(), approach.goal,
                                                                return_goal))
                        if interact:
                            tutorial_interaction_attempted = True
                            tutorial_walk_attempted = True
                            tutorial_walk_state = "interaction_requested"
                    if respond:
                        try:
                            if normalize(task) == APPROACH_TASK or (slava_reg and intro):
                                slava_stand = bot.api.getbotposition()
                            bot.api.send_npc_dialog_response(key)
                            with lock:
                                if slava_reg and (intro or normalize(task) == APPROACH_TASK):
                                    choice = next(item["text"] for item in npc[2] if item["key"] == key)
                                    tutorial_trace.append(f"Дядя Слава · выбрано «{clean(choice)}», жду задание")
                                else:
                                    tutorial_trace.append("Ответ NPC передан движку; ждём новое задание")
                        except Exception as exc:
                            with lock:
                                tutorial_walk_state = "manual_stage"
                                tutorial_trace.append("Ошибка ответа NPC: " + type(exc).__name__)
                    elif interact:
                        try:
                            if slava_reg and approach.ready:
                                # Send the stopped, facing player before the context button.
                                # Sync can emit callbacks and must run outside the event lock.
                                if approach.route.heading is not None:
                                    bot.api.setbotrotation(approach.route.heading)
                                if not sync_standing(bot.api, approach.goal, ARRIVAL, inside=False):
                                    raise ValueError("Не удалось подтвердить остановку у Дяди Славы")
                                approach.interactions += 1
                            transport_diagnostics.mark("interaction", "requested_at")
                            transport_diagnostics.mark("interaction", "connected_at_request", bot.session.connected)
                            send_interaction(bot.api, CONTEXT_INTERACTION, "Дядя Слава")
                            transport_diagnostics.mark("interaction", "api_returned_at")
                            with lock:
                                tutorial_trace.append("Дядя Слава: взаимодействие передано движку; ждём NPC")
                        except Exception as exc:
                            with lock:
                                tutorial_walk_state = "interaction_failed"
                                tutorial_trace.append("Ошибка взаимодействия: " + type(exc).__name__)
                    elif point is not None and bot.api.getbottargetposition() is None:
                        with lock:
                            tutorial_walk_attempted = True
                            tutorial_last_point = point
                        try:
                            movement = bot.api.MoveToCoord(*point, mode="walk", stop_on_dialog=True)
                            tutorial_walk_state = "walk_started"
                            with lock:
                                tutorial_trace.append(f"Движение к точке {point} ({source}) запрошено, ID {movement}")
                        except Exception as exc:
                            tutorial_walk_state = "walk_failed"
                            with lock:
                                tutorial_trace.append("Ошибка движения: " + type(exc).__name__)
                if tutorial and not archive:
                    with lock:
                        current = kiosk_run
                        enabled = (current is not None and not modal and not manual and tutorial_walk_state != "manual_stage"
                                   and auth_state in ("authenticated", "submitted") and bot.session.connected
                                   and not story_disconnected and not manual_control_pending()
                                   and (not story_mode or (story_started and world_seen and story_guard.allowed
                                                          and menus.stage == "kiosk")))
                        if enabled:
                            kiosk_draws = dict(textdraws) if textdraws else None
                            inputs = (dict(map_icons), list(nearby_labels), checkpoint, frozen is False,
                                      bool(npc_keys or tutorial_npc))
                    # Movement and menu calls may synchronously emit another event.
                    try:
                        if last_kiosk_run is not None and (not enabled or last_kiosk_run is not current):
                            last_kiosk_run.stop(bot.api)
                        if (not story_mode and story_actions.stage == "kiosk" and current is None
                                and last_task_key == "вернуться к дяде славе"):
                            story_actions.enter("return_first")
                        last_kiosk_run = current if enabled else None
                        if enabled and current is kiosk_run:
                            line = story_actions.tick_kiosk(bot.api, current, *inputs, draws=kiosk_draws,
                                current=lambda: current is kiosk_run and bot.session.connected
                                and not story_disconnected and tutorial_walk_state != "manual_stage"
                                and not manual_control_pending()
                                and (not story_mode or (story_guard.allowed and menus.stage == "kiosk")))
                            if line:
                                with lock:
                                    tutorial_trace.append(line)
                        elif current is not None and current is kiosk_run:
                            if manual or tutorial_walk_state == "manual_stage" or manual_control_pending():
                                story_actions.status = "Киоск · ручное управление"
                            elif not bot.session.connected or story_disconnected:
                                story_actions.status = "Киоск · нет соединения с игрой"
                            elif auth_state not in ("authenticated", "submitted"):
                                story_actions.status = "Киоск · жду входа в игру"
                            else:
                                story_actions.status = "Киоск · жду подтверждения этапа сюжета"
                    except Exception as exc:
                        story_actions.status = "Киоск · ошибка " + type(exc).__name__
                medkit_ticked = False
                if (story_mode and not archive and not modal and not story_disconnected and story_started and world_seen
                        and story_guard.allowed and auth_state in ("authenticated", "submitted")
                        and not manual and not manual_control_pending() and tutorial_walk_state != "manual_stage"
                        and menus.stage != "kiosk"):
                    with lock:
                        action_stage = story_guard.snapshot()["stage_id"]
                        action_labels = list(nearby_labels)
                        action_checkpoint = checkpoint
                        action_icons = (dict(map_icons) if walking_back or menus.stage in BOARDING or menus.stage in BUY_TASKS
                                        or menus.stage == "parking" else {})
                        action_inventory = menus.inventory
                        inventory_at = menus.inventory_at
                        inventory_open = menus.inventory_open
                        action_cases = menus.cases
                        action_prizes = menus.prizes
                        action_rewards = menus.rewards
                        free_seconds = menus.free_prize_seconds
                        live_menu = menus.menu
                        action_draws = dict(textdraws) if live_menu or action_stage == "gift" else {}
                        action_npc = bool(npc_keys or tutorial_npc)
                        action_frozen = frozen
                    try:
                        story_actions.enter(action_stage)
                        action_api = bot.api
                        controls = menus.controls(action_api, live_menu, action_draws) if live_menu else action_api
                        action_dialog = action_api.GetDialog()
                        action_note = None
                        def current_action():
                            return (action_stage == menus.stage and story_guard.allowed and bot.session.connected
                                    and not story_disconnected and not manual_control_pending()
                                    and (action_stage != "repair_buy" or
                                         (menus.menu is None and not menus.inventory_open and not menus.next_prompt()))
                                    and not (tutorial_npc or npc_keys or menus.shop_guide_pending or menus.shop_error))

                        if action_stage != menus.stage or not story_guard.allowed:
                            action_note = None
                        elif story_actions.pending_dialog(action_dialog):
                            if not action_npc:
                                if action_stage == "parking":
                                    transport.remember(action_api)
                                if action_stage in BUY_TASKS and not at_cashier(action_api):
                                    story_actions.status = "24/7 · жду подтверждения позиции у кассы"
                                else:
                                    action_note = story_actions.tick_dialog(
                                        action_api, action_stage, action_dialog, current=current_action,
                                        station=menus.station, before_repair_buy=menus.before_repair_purchase)
                        elif action_npc:
                            if tutorial_walk_state == "npc_answered":
                                story_actions.status = "Ответ отправлен, жду новое задание"
                            else:
                                story_actions.status = "Открыт диалог NPC, проверьте доступные ответы"
                        else:
                            sync = action_api.getbotsyncstate()
                            can_walk = action_frozen is False and sync == "onfoot"
                            if (action_stage == "drive_style" and menus.garage.arrived
                                    and (live_menu is None or menus.garage.sent)
                                    and "style_buy" not in story_actions.sent):
                                garage = menus.garage
                                style_status = garage.tick(
                                    action_api, time.monotonic(),
                                    lambda: menus.garage is garage and story_guard.allowed
                                    and not story_disconnected and not manual_control_pending())
                                if style_status != story_actions.status:
                                    story_actions.status = action_note = style_status
                            elif (video_busy and action_stage == video_stage
                                  and not (action_stage == "drive_style" and live_menu is not None)):
                                if trip_status:
                                    story_actions.status = trip_status
                                elif drive_busy:
                                    story_actions.status = drive.status
                                    if (drive.finish == "exit" and not drive.failed and action_frozen is False
                                            and current_action()):
                                        wait = (menus.station.parking_wait(action_api, time.monotonic())
                                                if action_stage == "leave_fuel" else None)
                                        if wait:
                                            story_actions.status = wait
                                        else:
                                            action_note = transport.exit(story_actions, action_api, parking=parking_goal)
                                elif recording.failed or (recording.awaiting_task and recording.finish):
                                    story_actions.status = recording.status
                                elif recording.finish == "door" and action_stage in SHOP_STAGES:
                                    story_actions.status = shop_visit.stand(
                                        action_api, stage=action_stage,
                                        current=lambda: menus.stage == action_stage and story_guard.allowed
                                        and not story_disconnected and bot.session.connected and frozen is False
                                        and not manual_control_pending() and not menus.shop_guide_pending
                                        and not story_actions.pending_dialog(action_api.GetDialog()))
                                elif recording.finish == "door" and action_stage in SHOP_EXITS and can_walk:
                                    if (action_stage == "exit_second_shop"
                                            and recording.clock() - recording.arrived_at < 2.10):
                                        # Stand on the marker first. A transfer cancels this door leg.
                                        story_actions.status = "24/7 · у двери, жду выхода на улицу"
                                    else:
                                        action_note = story_actions.tick_shop_exit(
                                            action_api, action_stage, current=lambda: frozen is False and current_action())
                                elif recording.finish == "interact" and action_stage == "canister" and can_walk:
                                    action_note = story_actions.tick_pump(
                                        action_api, menus.station,
                                        current=lambda: not story_actions.pending_dialog(action_api.GetDialog())
                                        and frozen is False and current_action())
                                elif (recording.finish == "door" and action_stage == "enter_mine" and can_walk
                                      and recording.clock() - recording.arrived_at < 1):
                                    # The entrance usually transfers the player on contact.
                                    story_actions.status = "Вход в шахту · жду перехода в интерьер"
                                elif recording.finish in ("door", "interact") and can_walk:
                                    label = {"enter_mine": "Вход в шахту", "exit_mine": "Выход из шахты",
                                             "uniform": "Рабочая форма", "deliver_ore": "Лента сдачи руды",
                                             "quit_mine": "Прораб"}.get(action_stage, "Точка задания")
                                    if "route_interaction" not in story_actions.sent:
                                        if recording.sync_marker(action_api):
                                            action_note = story_actions._once("route_interaction",
                                                lambda: send_interaction(action_api, CONTEXT_INTERACTION, label), label)
                                        else:
                                            story_actions.status = f"{label} · жду остановки на метке"
                                    elapsed = int(recording.clock() - recording.arrived_at)
                                    if (elapsed >= 10 and action_note is None and "ошибка" not in story_actions.status
                                            and "отклонён" not in story_actions.status):
                                        story_actions.status = f"{label} · {elapsed} с без смены задания или позиции"
                                else:
                                    story_actions.status = recording.status
                            elif action_stage == "drive_shop" and (not video_ready or video_stage != action_stage):
                                story_actions.status = "24/7 · жду разрешения на движение"
                            elif action_stage in ("return_first", "return_final") and at_recorded_stop:
                                story_actions.status = ("У Дяди Славы · жду диалог" if tutorial_interaction_attempted
                                                        else "У Дяди Славы · жду надпись с именем NPC")
                            elif action_stage == "parking" and can_walk:
                                action_note = transport.parking(story_actions, action_api, slava_stand,
                                    action_checkpoint, action_icons,
                                    lambda: send_interaction(action_api, CONTEXT_INTERACTION, "Парковка"))
                            elif ((walking_back and action_stage == "exit_shop" and can_walk and can_move)
                                  or (action_stage in ENTER_CAR and can_walk)
                                  or (action_stage == "drive_style" and can_walk and transport.parked
                                      and live_menu is None and not menus.garage.arrived
                                      and action_api.getbotinterior() == 0)):
                                action_note = transport.enter(
                                    story_actions, action_api, action_stage, action_checkpoint, action_icons,
                                    call_pending=menus.return_call,
                                    current=lambda: current_action() and frozen is False and menus.menu is None
                                    and not story_actions.pending_dialog(action_api.GetDialog()))
                            elif (action_frozen is False and action_stage in ("medkit_buy", "canister", "enter_mine")
                                  and transport.driving_assigned(action_api) and current_action()):
                                action_note = transport.exit(story_actions, action_api)
                            elif action_stage in ITEM_TASKS:
                                if action_stage == "medkit_use" and menus.medkit_notice and story_actions.medkit is None:
                                    story_actions.status = "Аптечка уже применена · жду смены задания"
                                elif (action_stage == "medkit_use" and (sync != "onfoot"
                                        or action_api.getbotinterior() != 1 or action_api.getbottargetposition() is not None)):
                                    story_actions.status = "Аптечка · жду остановки у прилавка в 24/7"
                                else:
                                    action_note = story_actions.tick_inventory(
                                        action_api, action_stage, action_inventory, inventory_open,
                                        received_at=inventory_at,
                                        current=lambda: not story_actions.pending_dialog(action_api.GetDialog())
                                        and not (action_stage == "medkit_use" and (
                                            menus.medkit_notice or action_api.getbotinterior() != 1
                                            or action_api.getbotsyncstate() != "onfoot"
                                            or action_api.getbottargetposition() is not None
                                            or (inventory_open and not menus.personal_inventory)))
                                        and menus.inventory is action_inventory and menus.inventory_open == inventory_open
                                        and current_action() and not menus.next_prompt())
                                    medkit_ticked = action_stage == "medkit_use"
                            elif (action_stage == "repair_buy" and recording.key == "repair_buy.walk"
                                  and recording.finish == "handoff" and time.monotonic() - recording.arrived_at < 3.15):
                                # Keep the recorded delay before interacting with the live counter.
                                story_actions.status = "24/7 · у кассы, готовлюсь открыть список товаров"
                            elif action_stage in BUY_TASKS:
                                action_note = story_actions.tick_shop(action_api, action_stage, action_labels,
                                    action_api.getbotposition(), action_frozen is False and action_api.getbotsyncstate() == "onfoot",
                                    icons=action_icons, current=lambda: frozen is False and current_action())
                            elif action_stage == "drive_style":
                                get_style = getattr(action_api, "get_story_styling_menu", None)
                                style_menu = get_style() if callable(get_style) else live_menu
                                if isinstance(style_menu, dict) and style_menu.get("open") is True:
                                    action_note = story_actions.tick_styling(
                                        action_api if callable(get_style) else controls, action_stage, style_menu,
                                        action_api.getbottargetposition() is None)
                            elif action_stage == "refuel":
                                get_quote = getattr(action_api, "get_story_fuel_quote", None)
                                quote = get_quote() if callable(get_quote) else live_menu
                                if not transport.driving_assigned(action_api) or action_api.getbottargetposition() is not None:
                                    story_actions.status = "АЗС · жду остановки за рулём сюжетной машины"
                                elif quote is None and menus.station.offer is not None:
                                    action_note = story_actions.tick_station_offer(
                                        action_api, menus.station,
                                        current=lambda: transport.driving_assigned(action_api)
                                        and not story_actions.pending_dialog(action_api.GetDialog()) and current_action())
                                elif quote is None:
                                    story_actions.status = "АЗС · нет подтверждённого меню или адаптера оплаты"
                                elif (story_guard.allowed and menus.stage == action_stage and not story_disconnected
                                        and not manual_control_pending() and bot.session.connected):
                                    action_note = story_actions.tick_fuel(
                                        action_api if callable(get_quote) else controls, action_stage, quote, True)
                            elif action_stage == "gift":
                                if action_prizes or action_cases or story_actions.case_requested:
                                    action_note = story_actions.tick_case(action_api, action_stage, action_cases, action_prizes)
                                elif action_rewards:
                                    action_note = story_actions.tick_reward(action_api, action_stage, action_rewards)
                                elif free_seconds is not None and free_seconds == menus.free_prize_seconds:
                                    action_note = story_actions.tick_free_gift(action_api, action_stage, free_seconds)
                                elif not inventory_open and not menus.next_prompt():
                                    action_note = story_actions.tick_gift_button(action_api, action_stage, action_draws)
                            elif action_stage == "uniform":
                                mine_api = (mine_adapter.bind(action_api) if mine_adapter.matches(action_api) else controls)
                                action_note = story_actions.tick_mine(mine_api, action_stage, action_labels,
                                    action_api.getbotposition(), action_frozen is False and action_api.getbotsyncstate()=="onfoot",
                                     checkpoint=action_checkpoint,
                                     at_dig_site=recording.key == "dig.walk" and at_recorded_stop)
                            elif action_stage in DRIVE_TASKS:
                                story_actions.status = "Машина · жду управления и подтверждения позиции водителя"
                        if action_note:
                            with lock:
                                tutorial_trace.append(action_note)
                                if shop_visit and (action_stage in BUY_TASKS or action_stage in SHOP_EXITS
                                                   or action_stage == "medkit_use"):
                                    shop_visit.note(action_note)
                    except Exception as exc:
                        story_actions.status = "Ошибка действия: " + type(exc).__name__
                # A dialog, manual control or movement interrupts a long press.
                # Never count time spent outside the inventory handler.
                if story_mode and not medkit_ticked:
                    if story_actions.medkit_press is not None:
                        with lock:
                            if menus.inventory is story_actions.medkit_press.items:
                                menus.inventory_at = None
                    story_actions.cancel_medkit_press()
                execute_control(bot.api, auth_state)
                press_on_arrival(bot.api, auth_state)
                api = bot.api
                dialog = api.GetDialog()
                character = {
                    "id": api.getbotid(), "position": api.getbotposition(),
                    "target": api.getbottargetposition(), "interior": api.getbotinterior(),
                    "health": api.getbothealth(), "armour": api.getbotarmour(),
                    "money": api.getbotmoney(), "skin": api.getbotskin(),
                    "sync": api.getbotsyncstate(),
                    "dialog": safe_interface_value(dialog) if dialog else None,
                }
                scan_due = time.monotonic() >= next_label_scan
                if tutorial and scan_due:
                    scanning_slava = normalize(tutorial_task) in SLAVA_TASKS or (spawn_queued and last_task_key is None)
                    scanning_shop = story_mode and menus.stage in BUY_TASKS
                    frequent = scanning_shop or kiosk_run is not None or (scanning_slava and not tutorial_interaction_attempted)
                    next_label_scan = time.monotonic() + (1.0 if frequent else 5.0)
                    position = character["position"]
                    labels = []
                    try:
                        for label_id, label in api.getall3dtextlabels().items():
                            if label.get("attached_player_id") != 65535 or label.get("attached_vehicle_id") != 65535:
                                continue
                            point = (label["x"], label["y"], label["z"])
                            distance = math.dist(position, point)
                            if distance <= 100:
                                labels.append({"id": label_id, "text": clean(label.get("text"))[:120],
                                               "position": [round(v, 2) for v in point], "distance": round(distance, 1)})
                        labels.sort(key=lambda item: (scanning_slava and not is_slava_label(item["text"]),
                                                      scanning_shop and "/buy" not in item["text"].lower(),
                                                      item["distance"]))
                        labels = labels[:10]
                        with lock:
                            old = {item["id"] for item in nearby_labels}
                            for item in labels:
                                if item["id"] not in old:
                                    tutorial_trace.append(f"3D label {item['id']}: {item['text']} {item['position']}")
                            nearby_labels = labels
                    except (ValueError, TypeError, KeyError, RuntimeError):
                        if scanning_slava:
                            with lock:
                                nearby_labels = []
                if tutorial and scan_due and door_target is not None:
                    # Both 24/7 entrances transfer by proximity. Discard old pickup diagnostics.
                    with lock:
                        nearby_pickups = []
                        pickup_scan = None
                elif tutorial and scan_due:
                    try:
                        pickups = []
                        all_pickups = api.getallpickups()
                        for pickup_id, pickup in all_pickups.items():
                            point = (pickup["x"], pickup["y"], pickup["z"])
                            distance = math.dist(position, point)
                            if distance <= 25:
                                pickups.append({"id": pickup_id, "model": pickup["model_id"],
                                                "type": pickup["spawn_type"],
                                                "position": [round(v, 2) for v in point],
                                                "distance": round(distance, 2)})
                        with lock:
                            pickup_scan = {"state": "ok", "total": len(all_pickups), "within_25m": len(pickups)}
                            nearby_pickups = sorted(pickups, key=lambda item: item["distance"])[:15]
                    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
                        with lock:
                            nearby_pickups = []
                            pickup_scan = {"state": "error", "error": type(exc).__name__}
                intro_complete = ((archive is not None and archive.verified_reward())
                                  or (archive is None and story_guard is not None and story_guard.completed))
                if intro_complete and post_quests is None:
                    if slava_reg:
                        # SLAVA REG (existing accounts) ends as it originally
                        # did: as soon as the server-verified 20 000 reward is
                        # in, report the terminal status and exit.  Returning
                        # from the worker closes the client socket, i.e. the
                        # bot disconnects from the server; main.py then sends
                        # account.json and launches the next queued account.
                        # No bank/post-story quests are started here.
                        tutorial_trace.append("Дядя Слава · сервер подтвердил выплату 20 000 ₽, отключаюсь от сервера")
                        report("stopped")
                        return 0
                    tutorial_trace.append("Дядя Слава · вводное обучение завершено; продолжаем постсюжетные задания")
                    activate_post_quests()
                report(auth_state)
            elif bot.session.is_handshake_recovery_pending():
                report("connecting")
            else:
                report("disconnected")
                return 1
            mine_poll = (story_mode and not story_disconnected and story_guard.allowed
                         and story_guard.snapshot()["stage_id"] == "uniform"
                         and "dialog" in story_actions.sent_by_stage.get("uniform", set())
                         and (menus.menu is not None or mine_adapter.matches(bot.api)
                              or callable(getattr(bot.api, "get_story_mine_state", None))))
            moving = (approach.move_id is not None
                      or (kiosk_run is not None and kiosk_run.move_id is not None))
            if story_mode and (kiosk_run is not None or drive.move_id is not None or recording.move_id is not None
                               or (not drive.failed and (drive.requested_at is not None or drive.still_since is not None))
                               or transport.return_move is not None or drive.finish == "exit"
                               or menus.next_prompt() is not None or
                               menus.stage in ENTER_CAR | {"parking", "approach", "return_first", "start_engine",
                                                           "medkit_buy", "medkit_use", "exit_shop",
                                                           "repair_buy", "exit_second_shop"}):
                moving = True
            delay = 0.05 if mine_poll or archive else 0.1 if moving else 1
            if handle is None:
                time.sleep(delay)
            else:
                handle.wait_loop(delay)
        report("stopped")
        return 0
    except Exception as exc:
        record_failure("error", "worker", type(exc).__name__)
        report("error")
        return 1
    finally:
        if bot is not None:
            try:
                if recording is not None:
                    recording.stop(bot.api)
                    drive.stop(bot.api)
                    transport.stop_return(bot.api)
            finally:
                bot.close()


if __name__ == "__main__":
    sys.exit(worker(Path(sys.argv[1]), sys.argv[2], engine=Path.cwd()))
