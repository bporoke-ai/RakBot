"""Offline checks for the supplied archive using the pinned client and no sockets."""
import hashlib
import json
from pathlib import Path
import os
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rakbot
sys.path.insert(0, os.environ.get("RAKBOT_TEST_ENGINE", str(rakbot.ENGINE)))

from bot import Bot
from samp.api import BotAPI
from samp.constants import RPC
from samp.interfaces import parse_json_payload
from samp.packets import PacketBuilder, RPCBuilder
from slava_source.driver import SourceStory, StorySync, STAGES, tutorial
from story_actions import StoryActions
from story_routes import RecordedRoute
from story_transport import StoryTransport


def dialog_payload(title, item):
    title, item = title.encode(), item.encode()
    return struct.pack("<HBB", 9, 2, len(title)) + title + bytes(2) + struct.pack("<I", len(item)) + item


class SourceTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.clock = SimpleNamespace(monotonic=lambda: self.now)
        for obj in (patch.object(tutorial, 'time', self.clock), patch('slava_source.driver.time', self.clock),
                    patch('story_transport.time', self.clock), patch.object(Bot, '_load_scripts'),
                    patch.object(Bot, '_start_window_title_updater'),
                    patch('socket.socket.connect', side_effect=AssertionError),
                    patch('socket.socket.sendto', side_effect=AssertionError)):
            obj.start()
            self.addCleanup(obj.stop)
        self.sync = StorySync()
        bot = Bot("192.0.2.1", nickname="Test_Demo", sync_scheduler=self.sync, fps=50)
        self.api = bot.api
        self.session = bot.session
        self.session.connected = True
        self.session._sender = Mock()
        self.player = bot.session.players.bot
        self.vehicle = StoryTransport()
        self.vehicle.car = (9, 1)
        self.driver = SourceStory(self.api, self.vehicle, RecordedRoute(self.clock.monotonic),
                                  StoryActions(), lambda text: None)
        self.sync.driver = self.driver
        self.state = self.driver.state
        self.player.set_vehicle_state(9)
        self.api.setbotvehicle = Mock(return_value=True)
        self.player.interior = 0

    def tick(self, dt=0, frozen=False):
        self.now += dt
        self.driver.tick(ready=True, frozen=frozen, kiosk=None, icons={}, labels=[], checkpoint=None)

    def quest(self, n):
        self.driver.quest(tutorial.GOALS[n-1], STAGES[n])
        self.tick()
        self.assertEqual(self.state['stage'], n)

    def screen(self, gui, **data):
        self.driver.screen(gui, data)
        self.tick()

    def sent(self, gui):
        result = []
        for c in self.session._sender.send.call_args_list:
            raw = c.args[0]
            if raw[0] == 0x1b:
                payload = parse_json_payload(raw[1:])
                if payload['interface_id'] == gui:
                    result.append(payload['json'])
        return result

    def at(self, key, i):
        return struct.unpack_from('<3f', self.driver.tracks[key][i][1], 25)

    def drive(self, key):
        route = self.driver.tracks[key]
        self.player.update_position(*self.at(key, 0))
        start = self.now
        for num in range(5000):
            self.sync.send_vehicle_sync()
            packet = self.session._sender.send.call_args.args[0]
            self.assertEqual(packet[0], 0x22)
            self.assertEqual(struct.unpack_from('<H', packet, 1)[0], 9)
            idx = self.state['route_index']
            self.assertGreaterEqual(idx, 0, (key, self.state['stage']))
            self.assertEqual(packet[9:37], route[idx][1][9:37])
            self.assertEqual(packet[3:9], bytes(6) if self.state["route_done"] else route[idx][1][3:9])
            for v, recorded in zip(struct.unpack_from('<3f', packet, 37),
                                   struct.unpack_from('<3f', route[idx][1], 37)):
                self.assertAlmostEqual(v, 0 if self.state['route_done'] else recorded*1.25, places=5)
            if self.state['route_done']:
                break
            self.now += 0.025
        self.assertEqual(idx, len(route)-1)
        self.assertAlmostEqual(self.now-start, route[-1][0]/1.25, delta=0.15)
        self.assertEqual(self.player.get_position(), self.at(key, -1))
        self.assertEqual(self.player.get_velocity(), (0, 0, 0))
        self.session._sender.send.reset_mock()

    def skip(self, key):
        here = self.player.get_position()
        self.screen(13, o=1, t=5, b=0, s=71, d=10, k="Да", i="Хочешь пропустить поездку?")
        self.tick(1)
        self.assertFalse(self.sent(13))
        self.tick(.11)
        self.assertEqual(self.sent(13), [dict(c=13, t=0, s=71, b=0)])
        self.screen(13, **{"c": 1, "not": 1, "b": 0})
        self.tick(3)
        self.sync.send_vehicle_sync()
        self.assertEqual(self.player.get_position(), here)
        self.assertEqual(self.state["route_index"], -1)
        self.drive(key)

    def test_loaded_callbacks_and_tracks_from_supplied_zip(self):
        folder = Path(tutorial.__file__).parent
        files = sorted(folder.glob("tutorial_*_route.bin"))
        self.assertEqual(len(files), 8)
        digest = hashlib.sha256()
        for path in files:
            digest.update(path.read_bytes())
        self.assertEqual(digest.hexdigest(), "83a4ffb730ac34bd8614c0ada3e50cdb654d9127e383efec9681c181a9fce5a6")
        for callback in self.driver.callbacks.values():
            self.assertEqual(Path(callback.__code__.co_filename).resolve(), Path(tutorial.__file__).resolve())

    def test_all_stages_and_frames(self):
        self.assertEqual(len(tutorial.GOALS), 30)
        self.assertEqual(sum(map(len, self.driver.tracks.values())), 9168)
        for n in range(1, 31):
            self.quest(n)
            if n == 7:
                self.screen(65, o=1, t=2)
                self.tick(1.3)
                self.assertEqual(self.sent(65), [dict(t=2, b=1)])
                self.screen(114, o=1, d=2)
                self.tick(2.1)
                self.assertTrue(self.state["stage7_call_sent"])
            if n in (7, 12, 13, 15, 20, 28):
                self.drive(n)
            if n in (22, 29):
                self.skip(n)
        self.assertEqual(self.driver.progress()["stage"], 30)

    def test_stop_before_skip_while_moving_no_stale_rollback(self):
        self.quest(20)
        self.player.update_position(*self.at(20, 0))
        self.sync.send_vehicle_sync()
        self.quest(21)
        self.quest(22)
        for _ in range(60):
            self.now += .025
            self.sync.send_vehicle_sync()
        self.assertGreater(self.state['route_index'], 0)
        self.skip(22)
        self.assertEqual(self.player.get_position(), self.at(22, -1))

    def test_pause_resume_and_vehicle_change(self):
        self.quest(12)
        self.player.update_position(*self.at(12, 0))
        for _ in range(60):
            self.sync.send_vehicle_sync()
            self.now += .025
        i = self.state["route_index"]
        self.assertTrue(self.driver.command("tutorial_pause"))
        self.tick(25)
        self.sync.send_vehicle_sync()
        self.assertEqual(self.state["route_index"], i)
        self.assertEqual(self.player.get_velocity(), (0, 0, 0))
        self.driver.command("tutorial_resume")
        self.tick(.02)
        self.sync.send_vehicle_sync()
        self.assertTrue(i < self.state["route_index"] <= i+2)
        self.player.set_vehicle_state(11)
        self.tick(1)
        self.sync.send_vehicle_sync()
        self.assertLessEqual(self.state["route_index"], i+2)

    def dialog(self, title, item=""):
        self.driver.rpc(RPC.SCR_DIALOG_BOX, dialog_payload(title, item))

    def test_call_board_and_start_car(self):
        self.player.set_onfoot()
        self.vehicle.car = None
        pos = self.at(7, 0)
        self.player.update_position(2747.4, -2424.43, 21.83)
        self.api.getallvehicles = Mock(return_value={})
        self.quest(4)
        self.screen(10, o=1, c="Вызов транспорта")
        self.tick(.9)
        self.assertTrue(self.driver.actions.parking_called)
        row = dict(vehicle_id=9, model_id=1, **dict(zip("xyz", pos)))
        self.api.getallvehicles.return_value = {9: row}
        self.api.getvehicle = Mock(return_value=row)
        self.player.update_position(*pos)
        self.quest(5)
        self.api.setbotvehicle.assert_called_once_with(9, seat_id=0)
        self.player.set_vehicle_state(9)
        self.quest(6)
        self.tick(1.8)
        self.assertEqual(self.sent(13), [dict(c=13, t=0, s=3, b=2)])

    def test_second_shop_and_mine_job(self):
        self.player.set_onfoot()
        self.player.interior = 1
        self.player.update_position(1547.13, 414.24, 1001.04)
        self.quest(18)
        self.driver.rpc(RPC.CREATE_PICKUP, struct.pack('<iiifff', 201, 1, 1, *self.player.get_position()))
        self.dialog("Магазин 24/7", "Аптечка\nРемонтный набор")
        self.tick()
        self.screen(13, o=1, b=0, i="Цель изменена")
        for _ in range(10):
            self.tick(.31)
        self.assertEqual(self.sent(10), [dict(r=1, i="Ремонтный набор", l=1)])
        self.tick(10)
        self.assertEqual(self.sent(13), [dict(c=13, t=1, s=-1, b=0)])
        self.assertEqual(len(self.sent(10)), 1)
        self.player.interior = 3
        self.player.update_position(540.21, 515.75, 1000.31)
        self.quest(24)
        self.dialog("Работа шахтера")
        self.tick()
        self.tick(.9)
        self.assertTrue(self.driver.hired)

    def test_repair_steps_to_counter_and_interacts_after_pickups_without_reply(self):
        self.player.set_onfoot()
        self.player.interior = 1
        self.player.update_position(1546.903, 415.0, 1001.043)
        self.sync.enabled = True
        self.api.sendchat = Mock()
        # PyRakBR still caches the previous dialog after it has been answered.
        self.session.chat._handle_show_dialog({
            "dialog_id": 41, "dialog_style": 0, "dialog_title": "Покупка канистры",
            "dialog_button1": "Да", "dialog_button2": "Нет",
        })
        self.api.SendDialogResponse(r=1)
        self.assertEqual(self.api.GetDialog()["dialog_id"], 41)
        self.session._sender.send.reset_mock()
        self.quest(18)
        self.driver.rpc(RPC.CREATE_PICKUP, struct.pack("<iiifff", 1000, 1314, 23, 1547.15, 414.35, 1001.04))
        for _ in range(32):
            self.tick(.32)
        self.assertGreater(self.state["repeat_pickup_count"], 5)
        target = self.driver.legs["exit_second_shop.walk"]["points"][0]
        self.assertIsNotNone(self.api.getbottargetposition())
        self.session.stream._handle_pickup_create(dict(
            pickup_id=1000, model_id=1314, spawn_type=23, x=1547.15, y=414.35, z=1001.04))
        self.player.update_position(*target)
        self.api.StopMoveToCoord()
        self.tick(.32)
        command = PacketBuilder.rpc_build("picked_up_interact", 1000)
        self.session._sender.send.assert_any_call(command, rpc_name="picked_up_interact")
        self.assertEqual(self.sent(10), [])
        self.dialog("Магазин 24/7", "Аптечка\nРемонтный набор")
        self.tick()
        self.tick(1.5)
        self.assertEqual(self.sent(10), [dict(r=1, i="Ремонтный набор", l=1)])
        self.tick(12)
        self.api.sendchat.assert_not_called()
        self.assertEqual(sum(call.args == (command,) for call in self.session._sender.send.call_args_list), 1)
        self.assertEqual(len(self.sent(10)), 1)
        self.quest(19)

    def test_lost_car_after_return_skip(self):
        self.quest(28)
        self.quest(29)
        self.screen(13, o=1, t=5, b=0, s=71, d=10, k="Да", i="Хочешь пропустить поездку?")
        self.tick(1.2)
        self.screen(13, **{"c": 1, "not": 1, "b": 0})
        self.player.set_onfoot()
        self.player.update_position(2768.04, -1994.95, 26.96)
        self.tick()
        self.assertFalse(self.driver.foot_return)
        self.tick(2.1)
        self.assertTrue(self.driver.foot_return)
        self.assertTrue(self.state["route_skip"])

    def test_shop_purchase_and_use(self):
        self.player.set_onfoot()
        self.player.interior = 1
        self.player.update_position(1547.13, 414.24, 1001.04)
        self.quest(8)
        self.driver.rpc(RPC.CREATE_PICKUP, struct.pack('<iiifff', 201, 1, 1, *self.player.get_position()))
        self.dialog("Магазин 24/7", "2. Аптечка")
        for _ in range(10):
            self.tick(.31)
        self.assertGreaterEqual(self.state['repeat_pickup_count'], 5)
        self.assertGreater(self.state['shop_status_count'], 0)
        self.assertEqual(self.sent(10), [dict(r=1, i="2. Аптечка", l=1)])
        self.api.open_inventory = Mock(return_value=True)
        self.quest(9)
        self.tick(.1)
        self.api.open_inventory.assert_called_once_with()
        self.screen(33, o=1, it=[22])
        self.tick(3.1)
        self.assertEqual(self.sent(33), [dict(ga=22, os=1, s=1, t=19)])
        self.quest(10)
        self.tick(.4)
        self.assertEqual(self.sent(33)[-1], dict(t=16))

    def test_hints_kiosk_styling_fuel_mine_and_gift(self):
        self.quest(2)
        self.screen(87, o=1, id=23)
        self.tick(.9)
        self.screen(3, o=1, m=100000)
        self.tick(.9)
        self.tick(.2)
        self.assertEqual(self.sent(87), [dict(c=1)])
        self.assertEqual(self.sent(3), [dict(r=8, t=1)])
        self.quest(12)
        self.screen(28, o=1)
        self.tick(5)
        self.assertEqual(self.sent(28), [dict(t=1,d="FF840410",m=-1)])
        self.quest(14)
        self.screen(2, o=1, m=30)
        self.tick(1.2)
        self.assertEqual(self.sent(2), [dict(f=1,t=0,v=30)])
        self.quest(24)
        self.screen(31, o=1, g=1, p_max=50)
        self.tick(9.2)
        self.screen(31, o=1, g=2)
        self.tick(.9)
        self.assertEqual(self.sent(31), [dict(t=1), dict(s=1)])
        self.quest(30)
        self.screen(127, o=1, cdata=[dict(id=i) for i in range(1,5)])
        self.tick(1)
        self.tick(.6)
        self.assertEqual(self.sent(127), [dict(cmd=8,pg=1,vn=[4,2,3,1]),dict(cmd=4,id=4,pg=1)])
        self.screen(73, bcc=0, cc=1)
        self.tick(5)
        self.screen(73, t=2, pr=[11])
        self.tick(6)
        self.screen(73, bcc=1)
        self.tick(1.5)
        self.assertEqual(self.sent(73), [dict(cs=2,t=2,type=1),dict(bt1=[11],t=3),dict(d=1,t=4)])
        self.screen(13, o=1, i="Получено 20.000 ₽")
        self.assertFalse(self.driver.progress()["completed"])
        self.driver.money_added(100, 300)
        self.tick()
        self.assertFalse(self.driver.progress()["completed"])
        self.driver.money_added(20_000, 20_300)
        self.tick()
        self.assertTrue(self.driver.progress()["completed"])


class SharedWorkerTest(unittest.TestCase):
    def test_story_clients_use_shared_runtime_and_isolated_controls(self):
        sessions = {}

        def fake_connect(api):
            session = api.session
            session._init_game_received.set()
            session.connected = True
            session.registration.status = lambda: {"state": "authenticated"}
            session._emit_callback("onQuestTask", tutorial.GOALS[0])
            sessions[session.nickname] = session
            return True

        def fake_disconnect(api):
            api.session.connected = False

        def await_status(path, matches):
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                try:
                    status = json.loads(path.read_text())
                except FileNotFoundError:
                    time.sleep(0.01)
                    continue
                if matches(status):
                    return status
                time.sleep(0.01)
            self.fail(f"Expected status was not published for {path}")

        engine = Path(os.environ.get("RAKBOT_TEST_ENGINE", str(rakbot.ENGINE)))
        handles = []
        with tempfile.TemporaryDirectory() as profiles, patch.dict(os.environ, {"BBOT_SUBPROCESS": "0"}), \
                patch.object(rakbot, "prepare_engine", return_value=engine), \
                patch.object(BotAPI, "connect", fake_connect), patch.object(BotAPI, "disconnect", fake_disconnect), \
                patch.object(Bot, "_load_scripts"), patch("socket.socket.connect", side_effect=AssertionError), \
                patch("socket.socket.sendto", side_effect=AssertionError):
            try:
                for nick in ("Quest_One", "Quest_Two"):
                    handle, status = rakbot.launch("192.0.2.1", 7777, nick, "auto", tutorial=True,
                                                   profile_root=Path(profiles))
                    handles.append((handle, status))
                    self.assertIsInstance(handle, rakbot.BotProcessHandle)
                    self.assertEqual(handle.pid, os.getpid())
                    await_status(status, lambda data: data.get("story_source") and data.get("tutorial_stage") == 1)

                first, first_status = handles[0]
                second_status = handles[1][1]
                self.assertIsNot(sessions["Quest_One"].api._local_emitter, sessions["Quest_Two"].api._local_emitter)
                self.assertTrue(first.enqueue_control({"action": "tutorial_pause", "time": time.time()}))
                await_status(first_status, lambda data: data.get("story_paused"))
                self.assertFalse(await_status(second_status, lambda data: data.get("story_source"))["story_paused"])
                self.assertTrue(first.enqueue_control({"action": "tutorial_resume", "time": time.time()}))
                await_status(first_status, lambda data: not data.get("story_paused"))

                session = sessions["Quest_One"]
                session._sender = Mock()
                player = session.players.bot
                player.set_onfoot()
                player.interior = 1
                player.update_position(1546.90, 415.00, 1001.04)
                session._emit_callback("onQuestTask", tutorial.GOALS[17])
                await_status(first_status, lambda data: data.get("tutorial_stage") == 18)
                for rpc, payload in (
                    (RPC.CREATE_PICKUP, struct.pack("<iiifff", 1000, 1314, 23, 1547.15, 414.35, 1001.04)),
                    (RPC.SCR_DIALOG_BOX, dialog_payload("Магазин 24/7", "6. Ремонтный набор")),
                ):
                    session._emit_callback("onReceiveRPC", rpc, payload, key=rpc)
                await_status(first_status, lambda data: any("repair purchase sent stage=18" in line
                                                            for line in data.get("tutorial_trace", ())))
                packets = [call.args[0] for call in session._sender.send.call_args_list]
                expected = RPCBuilder.create(RPC.PICKED_UP_INTERACT, tutorial.REPAIR_SHOP_STATUS)
                self.assertIn(PacketBuilder.rpc(expected), packets)
                replies = [parse_json_payload(raw[1:]) for raw in packets if raw[:1] == b"\x1b"]
                self.assertIn({"r": 1, "i": "6. Ремонтный набор", "l": 0},
                              [reply["json"] for reply in replies if reply["interface_id"] == 10])
                session._emit_callback("onQuestTask", tutorial.GOALS[18])
                await_status(first_status, lambda data: data.get("tutorial_stage") == 19)
                self.assertEqual(first.account_snapshot["password"], "444444")
                session._emit_callback("onQuestTask", tutorial.GOALS[29])
                await_status(first_status, lambda data: data.get("tutorial_stage") == 30)
                session.players.bot.money = 200
                money_rpc = {"type": "rpc", "parsed_payload": {"state": "give_player_money", "amount": 20_000}}
                session.players.process_packet(money_rpc)
                self.assertEqual(session.api.getbotmoney(), 20_200)
                session._emit_callback("OnSetMoney", 20_000)
                time.sleep(.15)
                self.assertIsNone(first.poll())
                session._emit_callback("onReceiveJSON", 13, {"o": 1, "i": "Получено 20 000 ₽"}, key=13)
                final = await_status(first_status, lambda data: data.get("story_reward"))
                self.assertEqual(first.wait(timeout=4), 0)
                self.assertEqual(final["state"], "stopped")
                self.assertEqual(final["story_reward"], {"amount": 20_000, "balance_after": 20_200})
                self.assertIsNone(handles[1][0].poll())
            finally:
                for handle, _ in handles:
                    handle.terminate()
                for handle, _ in handles:
                    handle.wait(timeout=4)


if __name__ == '__main__':
    unittest.main()
