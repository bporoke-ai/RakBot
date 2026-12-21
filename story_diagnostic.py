"""Bounded, account-free observations for the optional single-client Slava test."""
from ipaddress import IPv4Address
import os
import time

from story_guard import OPTIONAL_TASKS
from story_report import slava_report


TERMINAL = {"timeout", "closed", "error", "registration_required", "nickname_taken",
            "connection_failed", "disconnected", "stopped", "handshake_timeout",
            "connection_rejected", "transport_error", "server_timeout"}


def test_endpoint():
    value = os.environ.get("BOT_TUTORIAL_TEST_ENDPOINT", "").strip()
    host, _, port = value.partition(":")
    try:
        ip = IPv4Address(host)
    except ValueError:
        return None
    if (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and port.isascii() and port.isdecimal() and len(port) <= 5
            and 1 <= int(port) <= 65535 and value == f"{ip}:{int(port)}"):
        return str(ip), int(port)
    return None


def utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class SlavaDiagnostic:
    def __init__(self, now):
        self.started = utc()
        self.deadline = now + 1200
        self.last_change = now
        self.progress = None
        self.history = []
        self.entered_world = False
        self.stage = self.task = None
        self.reward_verified = False

    def observe(self, details, now):
        if not isinstance(details, dict) or not details:
            return
        status = slava_report(details)
        if self.history and status == self.history[-1]["status"]:
            return
        self.history.append({"utc": utc(), "status": status})
        if len(self.history) > 180:
            del self.history[20]  # Keep startup plus the latest 160 changes.
        self.entered_world |= status.get("in_world") is True
        self.reward_verified |= status["reward_verified"]
        stage = status["story_progress"]
        if stage.get("stage_id"):
            self.stage = stage["stage_id"]
            self.task = (OPTIONAL_TASKS[self.stage][1][0] if self.stage in OPTIONAL_TASKS
                         else stage["recording"]["task"])
        player = status["character"]
        position = tuple(round(n, 1) for n in player.get("position", ()))
        progress = (status.get("state"), stage, position, player.get("sync"), player.get("interior"),
                    status["story_route"].get("index"), status["story_medkit_result"],
                    status["story_styling"], status["story_work"], status["story_finish"])
        if progress != self.progress:
            self.progress = progress
            self.last_change = now

    def outcome(self, now, *, stopped, exited):
        status = self.history[-1]["status"] if self.history else {}
        if stopped:
            return "cancelled"
        if self.reward_verified:
            return "tutorial_money_verified"
        progress = status.get("story_progress", {})
        if progress.get("completed"):
            return "completed"
        if progress.get("blocked"):
            return "story_order_blocked"
        if status.get("story_finish", {}).get("stage") == "blocked":
            return "gift_blocked"
        if status.get("story_styling", {}).get("failed"):
            return "styling_failed"
        if status.get("story_work", {}).get("station_call_complete") is False:
            return "story_missing_station_call"
        if status.get("state") in TERMINAL:
            return status["state"]
        if exited:
            return status.get("failure", {}).get("code", "process_exited")
        if now >= self.deadline:
            return "timeout"
        if now - self.last_change >= (75 if self.stage else 120):
            return "stage_timeout" if self.stage else "waiting_quest_timeout"
        return None

    def report(self, result):
        return {"test": "slava", "result": result, "started_at": self.started, "finished_at": utc(),
                "last_stage": self.stage, "last_task": self.task, "entered_world": self.entered_world,
                "reward_verified": self.reward_verified, "reward_scope": "tutorial_money_only",
                "snapshots": self.history}
