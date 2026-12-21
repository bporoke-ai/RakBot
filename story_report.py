"""Build a shareable Slava snapshot without copying account data or raw server text."""
import math

from story_finish import STATUS as GIFT_STATES
from story_gps import point
from story_guard import MILESTONES, OPTIONAL_TASKS
from story_reference import reference_matches
from story_reference_routes import tracks
from story_routes import routes

STAGES = {item["id"]: item for item in MILESTONES}
STATES = ("connecting", "idle", "registering", "logging_in", "authenticated", "submitted",
          "closed", "timeout", "connection_failed", "handshake_timeout", "connection_rejected",
          "transport_error", "server_timeout", "disconnected", "stopped", "error",
          "registration_required", "nickname_taken")
WORK_COUNTS = ("recommended_octane", "fuel_requested_liters", "fuel_cost", "fuel_liters",
               "mine_start", "mine_target", "mine_scale", "ore_delivered_kg", "shift_ore_kg", "shift_rubles")
WORK_FLAGS = ("fuel_next_task", "canister_next_task", "repair_next_task", "ore_task_seen",
              "station_call_complete", "mine_wait_input", "fuel_canister_requested", "shop_repair_requested",
              "repair_hint_requested", "repair_hint_closed", "mine_job_requested", "mine_end_requested")
AWARD_COUNTS = ("award_rubles", "award_xp", "license_days", "coupon_days", "rubles", "level", "xp",
                "verified_money_delta")


def mapping(value):
    return value if isinstance(value, dict) else {}


def fields(data, *, counts=(), flags=(), positions=(), numbers=()):
    data = mapping(data)
    result = {k: data[k] for k in counts if type(data.get(k)) is int and 0 <= data[k] < 10**10}
    result.update({k: data[k] for k in flags if type(data.get(k)) is bool})
    result.update({k: xyz for k in positions if (xyz := point(data.get(k)))})
    result.update({k: data[k] for k in numbers if type(data.get(k)) in (int, float)
                   and math.isfinite(data[k]) and 0 <= data[k] < 10**10})
    return result


def work_evidence(details):
    return fields(details.get("story_work"), counts=WORK_COUNTS, flags=WORK_FLAGS)


def finish_evidence(details):
    source = mapping(details.get("story_finish"))
    result = fields(source, counts=AWARD_COUNTS, flags=("owned_case_used",))
    stage = source.get("stage")
    if isinstance(stage, str) and stage in GIFT_STATES:
        result["stage"] = stage
    return result


def money_verified(finish):
    """The observed balance change verifies only the cash part of the award."""
    delta = finish.get("verified_money_delta")
    return (finish.get("stage") == "verified" and finish.get("owned_case_used") is True
            and type(delta) is int and delta > 0 and delta == finish.get("rubles") == finish.get("award_rubles")
            and "xp" in finish and finish["xp"] == finish.get("award_xp"))


def route_evidence(details):
    route = mapping(details.get("story_route"))
    data = fields(route, counts=("index", "total"), numbers=("remaining",), positions=("target", "goal"))
    for field, available in (("leg", routes), ("reference", tracks)):
        name = route.get(field)
        if isinstance(name, str) and name in available():
            data[field] = name
    return data


def slava_report(details):
    # Only recognized enums, local captions, boolean flags and numbers can
    # reach the document. In particular, never export raw task or trace text.
    progress = mapping(details.get("story_progress"))
    stage = progress.get("stage_id")
    summary = fields(progress, counts=("stage", "total"), flags=("allowed", "completed"))
    summary.update(blocked=bool(progress.get("blocked")), unmapped=bool(progress.get("unmapped")))
    if isinstance(stage, str) and (stage in STAGES or stage in OPTIONAL_TASKS):
        summary["stage_id"] = stage
        if stage in STAGES:
            summary["recording"] = STAGES[stage]
    character = mapping(details.get("character"))
    player = fields(character, counts=("interior",), positions=("position", "target"))
    if character.get("sync") in ("onfoot", "vehicle", "driver", "invehicle", "passenger"):
        player["sync"] = character["sync"]
    finish = finish_evidence(details)
    report = fields(details, flags=("in_world", "frozen"))
    if details.get("state") in STATES:
        report["state"] = details["state"]
    failure = mapping(details.get("failure"))
    if failure.get("code") in STATES:
        report["failure"] = {"code": failure["code"]}
    checkpoint = details.get("checkpoint")
    if (isinstance(checkpoint, (list, tuple)) and len(checkpoint) == 4
            and point(checkpoint[:3]) and type(checkpoint[3]) in (int, float)
            and math.isfinite(checkpoint[3]) and checkpoint[3] >= 0):
        report["checkpoint"] = checkpoint
    report["map_icons"] = {str(key): xyz for key, marker in mapping(details.get("map_icons")).items()
                           if str(key).isascii() and str(key).isdecimal() and len(str(key)) <= 5
                           and isinstance(marker, dict) and marker.get("type") == 85 and marker.get("style") == 0
                           and (xyz := point(marker.get("position")))}
    report.update(
        story_progress=summary, character=player, story_route=route_evidence(details),
        story_reference=reference_matches(details.get("tutorial_task")),
        race_checkpoint=fields(details.get("race_checkpoint"), positions=("position", "next"),
                               counts=("type",), numbers=("radius",)),
        story_gps=fields(details.get("story_gps"), positions=("goal",), flags=("ambiguous",)),
        story_shop=fields(details.get("story_shop"), positions=("target",), flags=("inside",)),
        story_medkit_result=fields(details.get("story_medkit_result"), counts=("slot",), numbers=("before", "after"),
                                   flags=("confirmed", "advanced", "close_sent", "close_error")),
        story_styling=fields(details.get("story_styling"), flags=("arrived", "sent", "failed", "closed", "blocked")),
        story_work=work_evidence(details), story_finish=finish,
        reward_verified=money_verified(finish), reward_scope="tutorial_money_only",
    )
    return report
