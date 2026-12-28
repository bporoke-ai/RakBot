"""Offline checks for the supplied archive using the pinned client and no sockets."""
from pathlib import Path
import os
import struct
import sys
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import classic_rakbot as rakbot
sys.path.insert(0, os.environ.get("RAKBOT_TEST_ENGINE", str(rakbot.ENGINE)))

from bot import Bot
from samp.constants import RPC
from samp.interfaces import parse_json_payload
from samp.packets import PacketBuilder
from slava_source.classic_driver import SourceStory, StorySync, STAGES, tutorial
from story_actions import StoryActions
from story_routes import RecordedRoute
from story_transport import StoryTransport


class SourceTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.clock = SimpleNamespace(monotonic=lambda: self.now)
        for obj in (patch.object(tutorial, 'time', self.clock), patch('slava_source.classic_driver.time', self.clock),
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

    def test_poll_events_skips_intro_cinematic_without_tick(self):
        # Катсцена Cin_FTUE (gui 76) закрывается обработкой очереди экранов,
        # без движения и полного tick сюжета: так гейт регистрации не ждёт
        # задание, которое заблокировано этой катсценой.
        self.driver.screen(76, {"o": 1, "c": "Cin_FTUE-1"})
        self.assertEqual(self.sent(76), [])
        self.driver.poll_events()
        self.assertEqual(self.sent(76), [dict(t=1)])
        self.assertEqual(self.state["stage"], 0)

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
        title, item = title.encode(), item.encode()
        dialog = struct.pack("<HBB", 9, 2, len(title)) + title + bytes(2) + struct.pack("<I", len(item)) + item
        self.driver.rpc(RPC.SCR_DIALOG_BOX, dialog)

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

    def cashier(self, stage=18):
        self.player.set_onfoot()
        self.player.interior = 1
        self.player.update_position(1546.903, 415.0, 1001.043)
        self.quest(stage)

    def products(self, rows, style=5, dialog_id=9):
        title, button = "{0099FF}Магазин 24/7".encode(), "Купить".encode()
        info = rows.encode()
        raw = (struct.pack("<HBB", dialog_id, style, len(title)) + title
               + bytes([len(button)]) + button + b"\x00" + struct.pack("<I", len(info)) + info)
        self.driver.rpc(RPC.SCR_DIALOG_BOX, raw)

    def commands(self):
        return [c.args[0] for c in self.session._sender.send.call_args_list
                if c.kwargs.get("rpc_name") == "server_command"]

    def test_repair_buy_opens_list_at_recorded_stop(self):
        # Replay the second shop, starting at the end of repair_buy.walk.
        self.cashier(17)
        self.player.update_position(1546.90, 415.00, 1001.04)
        self.driver.trace = Mock()
        self.api.pickup_interact = Mock()
        self.api.SendPickup = Mock()
        self.screen(39, c=1)
        self.screen(39, o=1, m=5, t=4, mq="Купить ремонтный набор", mt=0, ma=1)
        self.screen(13, o=1, t=3, i="Цель изменена", d=3, s=-1, b=0)
        self.assertEqual(self.commands(), [])
        self.tick(.5)
        buy = PacketBuilder.rpc_build("server_command", "/buy")
        self.assertEqual(self.commands(), [buy])
        self.assertTrue(any("/buy" in c.args[0] for c in self.driver.trace.call_args_list))
        self.tick(3)
        self.assertEqual(self.sent(10), [])
        self.products("Название\tЦена\nАптечка\t300 руб\nРемонтный набор\t790 руб")
        self.tick()
        self.tick(2)
        self.tick(15)
        self.assertEqual(self.sent(10), [dict(r=1, l=1, i="Ремонтный набор")])
        self.assertEqual(self.commands(), [buy])
        self.api.pickup_interact.assert_not_called()
        self.api.SendPickup.assert_not_called()
        self.quest(19)
        self.assertEqual(self.driver.walk.key, "exit_second_shop.walk")

    def test_repair_command_requires_stopped_player_near_cashier(self):
        self.cashier()
        self.player.update_position(1544.9, 414.24, 1001.04)
        self.tick(.5)
        self.player.update_position(1546.90, 415.00, 1001.04)
        self.tick(.5, frozen=True)
        self.assertEqual(self.commands(), [])

    def test_repair_header_without_pickup(self):
        self.cashier()
        self.products("Название\tЦена\r\nАптечка\t300 руб\r\n{00CC00}Ремонтный набор\t790 руб")
        self.tick(frozen=True)
        self.tick(2, frozen=True)
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.sent(10), [dict(r=1, l=1, i="Ремонтный набор")])

    def test_repair_menu_before_quest_and_duplicate(self):
        self.cashier(17)
        rows = "1. Аптечка\t300 руб\n2. Ремонтный набор\t790 руб"
        self.products(rows, 4)
        self.tick()
        self.quest(18)
        self.tick(.7)
        self.products(rows, 4)
        self.tick(.8)
        self.products(rows, 4)
        self.tick(8)
        self.assertEqual(self.sent(10), [dict(r=1, l=1, i="2. Ремонтный набор")])

    def test_no_buy_after_dialog_closed_or_replaced(self):
        self.cashier()
        self.driver.rpc(RPC.CREATE_PICKUP, struct.pack('<iiifff', 201, 1314, 23, *self.player.get_position()))
        self.dialog("Магазин 24/7", "6. Ремонтный набор")
        self.tick()
        for _ in range(4):
            self.tick(.31)
        self.products("", dialog_id=65535)
        self.tick(2)
        self.assertFalse(self.sent(10))
        for items in ("Ремонтный набор\t790 руб\nРемонтный набор\t790 руб",
                      "6. Ремонтный набор\t10000 руб", "Неизвестный товар"):
            self.products(items, 4)
            self.tick()
            self.tick(3)
            self.assertFalse(self.sent(10))

    def test_repair_pickup_replaced_and_overlay(self):
        self.cashier()
        self.api.SendPickup = Mock()
        pickups = {201: dict(x=1547.13, y=414.24, z=1001.04, model_id=1314, spawn_type=23)}
        self.api.getallpickups = Mock(return_value=pickups)
        self.tick(.5)
        self.assertEqual(self.commands(), [PacketBuilder.rpc_build("server_command", "/buy")])
        self.api.SendPickup.assert_not_called()
        self.tick(5.1)
        self.api.SendPickup.assert_called_once_with(201)
        pickups[207] = pickups.pop(201)
        self.tick(5.1)
        self.api.SendPickup.assert_called_with(207)
        self.products("1. Букет\t150 руб\n2. Ремонтный набор\t790 руб", 4)
        self.screen(87, o=1, id=25)
        self.tick(1)
        self.assertEqual(self.sent(87), [dict(c=1)])
        self.tick(.6)
        self.assertEqual(self.sent(10), [dict(r=1, l=1, i="2. Ремонтный набор")])
        self.assertEqual(self.api.SendPickup.call_count, 2)

    def test_medkit_current_slot_once(self):
        self.cashier(9)
        self.screen(33, o=1, i=0, it=[58, 1, 0, 0, 0, 22, 1, 7, 0, 0])
        self.tick(1)
        self.screen(33, o=1, i=0, it=[22, 1, 0, 0, 0])
        self.tick(3.1)
        self.screen(33, o=1, i=0, it=[22, 1, 0, 0, 0])
        self.tick(3.1)
        self.assertEqual(self.sent(33), [dict(ga=22, os=0, s=0, t=19)])

    def test_no_use_on_trade_or_after_close(self):
        self.cashier(9)
        self.screen(33, o=1, i=1, it=[22, 1, 0, 0, 0])
        self.tick(4)
        self.screen(33, o=1, i=0, it=[22, 1, 7, 0, 0])
        self.driver.screen(33, {"t": 16})
        self.tick(4)
        self.screen(33, o=1, i=0, it=[58, 22, 0, 0, 0])
        self.tick(4)
        self.assertFalse(self.sent(33))

    def test_manual_selection_does_not_buy_twice(self):
        self.cashier()
        self.products("Название\tЦена\nАптечка\t300 руб\nРемонтный набор\t790 руб")
        self.tick()
        self.driver.dialog_answered({"dialog_id": 9}, 1)
        self.tick(3)
        self.assertTrue(self.state["counter"].sent)
        self.assertEqual(self.sent(10), [])

    def test_repair_regular_sixth_row_and_exit(self):
        self.cashier()
        self.products("1. Фейерверки\t50000 руб\n2. Аптечка\t300 руб\n3. Букет\t150 руб\n"
                      "4. Трость\t600 руб\n5. Билет\t400 руб\n{FFFFFF}6. Ремонтный набор\t790 руб", 4, 0)
        self.tick()
        self.session.chat.last_dialog = dict(self.state["counter"].dialog, updated_at=12)
        self.tick(1.5)
        self.assertEqual(self.sent(10), [dict(r=1, l=5, i="6. Ремонтный набор")])
        self.screen(87, o=1, id=24)
        self.quest(19)
        self.assertIsNone(self.api.getbottargetposition())
        self.tick(.2)
        self.assertEqual(self.sent(87), [dict(c=1)])
        self.assertEqual(self.driver.walk.key, "exit_second_shop.walk")
        self.assertIsNotNone(self.api.getbottargetposition())

    def test_repair_live_dialog_changed(self):
        self.cashier()
        self.products("Название\tЦена\nРемонтный набор\t790 руб")
        self.tick()
        self.session.chat.last_dialog = dict(self.state["counter"].dialog, dialog_info="Другой товар")
        self.tick(2)
        self.assertEqual(self.sent(10), [])

    def test_counter_no_reply_bounded_and_manual_retry(self):
        self.cashier()
        self.api.pickup_interact = Mock()
        for _ in range(6):
            self.tick(5.1)
        buy = PacketBuilder.rpc_build("server_command", "/buy")
        self.assertEqual(self.commands(), [buy])
        self.assertEqual(self.api.pickup_interact.call_count, 2)
        self.assertTrue(self.driver.command("tutorial_pickup"))
        self.tick(.1)
        self.assertEqual(self.commands(), [buy, buy])
        self.assertEqual(self.api.pickup_interact.call_count, 2)

    def test_repair_late_list_after_all_requests(self):
        self.cashier()
        self.api.pickup_interact = Mock()
        for _ in range(4):
            self.tick(5.1)
        self.assertEqual(self.sent(10), [])
        self.products("Аптечка\t300 руб\nРемонтный набор\t790 руб", 4)
        self.tick()
        self.tick(2)
        self.assertFalse(self.driver.command("tutorial_pickup"))
        self.tick(10)
        self.assertEqual(self.sent(10), [dict(r=1, l=1, i="Ремонтный набор")])
        self.assertEqual(self.commands(), [PacketBuilder.rpc_build("server_command", "/buy")])

    def test_shop_hud_before_door(self):
        self.player.set_onfoot()
        self.player.update_position(*self.driver.legs["enter_shop.walk"]["points"][0])
        self.quest(18)
        self.assertEqual(self.driver.walk.key, "enter_shop.walk")
        self.player.interior = 1
        self.player.update_position(*self.driver.legs["repair_buy.walk"]["points"][0])
        self.tick(.1)
        self.assertEqual(self.driver.walk.key, "repair_buy.walk")

    def test_car_finishes_if_next_quest_comes_early(self):
        for stage in (7, 13, 15):
            self.quest(stage)
            self.player.update_position(*self.at(stage, 0))
            self.sync.send_vehicle_sync()
            self.quest(stage + 1)
            for _ in range(len(self.driver.tracks[stage]) + 5):
                self.now += .05
                self.sync.send_vehicle_sync()
                if self.state["route_done"]:
                    break
            self.assertTrue(self.state["route_done"], stage)
            self.assertEqual(self.player.get_position(), self.at(stage, -1))
            self.assertEqual(self.player.get_velocity(), (0, 0, 0))

    def test_duplicate_canister_and_mine_dialog(self):
        for n, title in ((16, "Покупка канистры"), (24, "Работа шахтёра")):
            self.quest(n)
            self.session._sender.send.reset_mock()
            for _ in range(2):
                self.dialog(title)
                self.tick()
                self.tick(1)
            self.assertEqual(len(self.sent(10)), 1)
        self.assertTrue(self.state["hired"])

    def test_cancel_on_new_task_and_inventory_auto_close(self):
        self.cashier(9)
        self.screen(33, o=1, i=0, it=[22, 1, 7, 0, 0])
        self.driver.quest(tutorial.GOALS[9], "exit_shop")
        self.driver.screen(33, {"t": 16})
        self.tick(5)
        self.tick(1)
        self.assertFalse(self.sent(33))

    def test_second_shop_and_mine_job(self):
        self.player.set_onfoot()
        self.player.interior = 1
        self.player.update_position(1547.13, 414.24, 1001.04)
        self.quest(18)
        self.driver.rpc(RPC.CREATE_PICKUP, struct.pack('<iiifff', 201, 1, 1, *self.player.get_position()))
        self.dialog("Магазин 24/7", "6. Ремонтный набор")
        for _ in range(10):
            self.tick(.31)
        self.assertEqual(self.sent(10), [dict(r=1, i="6. Ремонтный набор", l=5)])
        self.player.interior = 3
        self.player.update_position(540.21, 515.75, 1000.31)
        self.quest(24)
        self.dialog("Работа шахтера")
        self.tick()
        self.tick(.9)
        self.assertTrue(self.state["hired"])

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
        # An open list is sufficient. Do not keep triggering the cashier.
        self.assertEqual(self.state["counter"].requests, [])
        self.assertTrue(self.state["counter"].sent)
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
        self.screen(13,o=1,i="Получено 20000")
        self.assertTrue(self.driver.progress()["completed"])


if __name__ == '__main__':
    unittest.main()
