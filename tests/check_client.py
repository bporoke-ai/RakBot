"""Run with a cached PyRakBR client. All game and Telegram traffic stays disabled."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import rakbot
from slava_routes import ROUTES
from story_guard import MILESTONES


def check(case):
    sys.path.insert(0, os.environ.get("RAKBOT_TEST_ENGINE", str(rakbot.ENGINE)))
    from bot import Bot
    from samp.api import BotAPI
    from samp.interfaces import InterfaceID
    from logic.events import emitter

    state = {"ticks": 0, "position": ROUTES[0].spawn, "responses": [], "next": None}
    registering = case in ("auto", "taken")
    invalid = case in ("taken", "registration_required")
    south = case == "south"
    if south:
        state["position"] = ROUTES[3].spawn

    def connect(api):
        state["api"] = api
        session = api.session
        session.connected = True
        session.send_json = Mock(return_value=True)
        registration = session.registration

        def server(message):
            registration.handle(dict(interface_id=InterfaceID.AUTH, json=message))

        server({"o": 1, "r": int(case in ("taken", "existing", "south"))})
        if invalid:
            session.send_json.assert_not_called()
            return True
        assert registration.state == ("registering" if registering else "logging_in")
        for _ in range(8):
            registration.next_send = 0
            registration.tick()
            if registration.pending:
                server({"t": 0})
            if registration.state in ("submitted", "authenticated"):
                break
        assert registration.state == ("submitted" if registering else "authenticated")
        api.getbotposition = lambda: state["position"]
        api.getbotsyncstate = lambda: "onfoot"
        api.getbottargetposition = lambda: None
        api.getbotinterior = lambda: 0
        api.getall3dtextlabels = lambda: {
            1: dict(text="Дядя Слава", attached_player_id=65535, attached_vehicle_id=65535,
                    **dict(zip("xyz", ROUTES[3 if south or state["responses"] else 0].goal)))}
        api.MoveToCoord = lambda *p, **kw: state.update(position=p) or 1
        api.pickup_interact = lambda n: state.update(next="intro" if not state["responses"] else "training")
        api.send_npc_dialog_response = lambda key: (
            state["responses"].append(key) or state.update(next="move" if key == 7 else "kiosk"))
        api.sendchat = Mock(side_effect=AssertionError)
        api.GetFreeReward = Mock(return_value=True)
        emitter.emit("onSpawn", api)
        emitter.emit("OnFreeze", api, False)
        return True

    def step(_):
        api = state["api"]
        state["ticks"] += 1
        action = state["next"]
        state["next"] = None
        if action == "intro":
            emitter.emit("onNpcDialog", api, "Дядя Слава", "Начнём?", 42,
                         [{"key": 7, "text": "Продолжить"}, {"key": 8, "text": "Отказаться"}])
        elif action == "move":
            state["position"] = ROUTES[3].spawn
            emitter.emit("OnSetPosition", api, *state["position"])
            emitter.emit("onQuestTask", api, MILESTONES[0]["task"])
        elif action == "training":
            emitter.emit("onNpcDialog", api, "Дядя Слава | Обучение", "Текст", 42, [{"key": 11, "text": "Хорошо"}])
        elif action == "kiosk":
            emitter.emit("onQuestTask", api, MILESTONES[1]["task"])
        if south and state["ticks"] == 22:
            # Inject later HUD captions to check callback wiring, without simulating a successful trip.
            for stage in MILESTONES[2:]:
                emitter.emit("onQuestTask", api, stage["task"])
            emitter.emit("DonatMenuOpen", api, 0, 0, False, [], 0)
        if south and state["ticks"] == 24:
            emitter.emit("onNotification", api, "Ты успешно завершил стартовое обучение!", "", False)
        if state["ticks"] >= 26:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    with (tempfile.TemporaryDirectory() as d, patch.object(rakbot, "DATA", Path(d)),
          patch.object(BotAPI, "connect", connect), patch.object(BotAPI, "is_connected", return_value=True),
          patch.object(Bot, "_load_scripts"), patch.object(Bot, "close"), patch("time.sleep", step),
          patch("socket.socket.connect", side_effect=AssertionError),
          patch("socket.socket.sendto", side_effect=AssertionError)):
        account = rakbot.get_profile("192.0.2.1", 7777, "Test_Demo")
        old = account.read_bytes()
        profile = rakbot.get_profile("192.0.2.1", 7777, "Test_Demo", pending=True)
        expected = profile.read_bytes()
        result = rakbot.worker(profile, "auto" if registering else "existing", True)
        info = json.loads(profile.with_name("status.json").read_text())
        assert not profile.exists()
        if invalid:
            assert result == 1 and info["state"] == ("nickname_taken" if case == "taken" else case)
            assert account.read_bytes() == old
        else:
            assert result == 0 and info["account_confirmed"], info["failure"]
            assert account.read_bytes() == expected
            assert json.loads(expected)["password"] not in json.dumps(info)
            assert state["responses"] == [7, 11], info["tutorial_trace"][-12:]
            state["api"].sendchat.assert_not_called()
            if south:
                state["api"].GetFreeReward.assert_called_once_with()
                assert info["story_progress"]["completed"]
            else:
                assert info["story_progress"]["stage_id"] == "kiosk"
        print(case, "OK")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for variant in ("existing", "auto", "taken", "registration_required", "south"):
            subprocess.run([sys.executable, __file__, variant], check=True, timeout=15)
    else:
        check(sys.argv[1])
