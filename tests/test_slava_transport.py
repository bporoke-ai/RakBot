"""RakSAMP kiosk, free transport list and engine prompts, without a game connection."""
import unittest
from unittest.mock import Mock, patch

from story_actions import StoryActions, dialog_choice
from story_kiosk import KioskRun, START
from story_reference_routes import tracks
from story_transport import PARKING, StoryTransport, engine_prompt


def marker(position):
    return {"type": 85, "style": 0, "position": position}


class RentalTests(unittest.TestCase):
    def test_free_row_with_or_without_action_column(self):
        dialog = dict(dialog_id=7, dialog_style=5, dialog_title="Вызов транспорта",
                      dialog_button1="Выбрать", dialog_button2="Назад")
        prefix = "Номер\tНазвание\tСтоимость\n1\tАвтомобиль\t500 руб\n"
        for row in ("2\tЛасточка дяди Славы\tБесплатно",
                    "«Ласточка дяди Славы»\t{00ff00}Бесплатно",
                    "2. «Ласточка» дяди Славы\tБесплатно\tВызвать"):
            dialog["dialog_info"] = prefix + row
            self.assertEqual(dialog_choice("parking", dialog), dict(r=1, l=1))
            self.assertIsNone(dialog_choice("enter_first", dialog))
            for bad in (row + "\n" + row, row.replace("Бесплатно", "300 руб"), row + "\t1 BC"):
                self.assertIsNone(dialog_choice("parking", dict(dialog, dialog_info=prefix + bad)))

    def test_parking_uses_unique_live_pin_excluding_previous_npc(self):
        api, interact = Mock(), Mock()
        api.getbotinterior.return_value = 0
        api.getbotposition.return_value = PARKING
        api.getbottargetposition.return_value = None
        actions, transport = StoryActions(), StoryTransport()
        actions.enter("parking")
        goal = (PARKING[0] + 2, *PARKING[1:])
        pins = {0: marker(START), 1: marker(goal)}
        transport.parking(actions, api, START, None, pins, interact)
        self.assertEqual(api.MoveToCoord.call_args.args, goal)
        interact.assert_not_called()
        api.getbotposition.return_value = goal
        for _ in range(2):
            transport.parking(actions, api, START, None, pins, interact)
        interact.assert_called_once()

    def test_unmarked_alternate_parking_requires_one_new_car_after_rental(self):
        car = dict(vehicle_id=17, model_id=123, x=102, y=100, z=20)
        for accepted, count in ((False, 1), (True, 2), (True, 1)):
            api = Mock()
            api.getbotposition.return_value = (100, 100, 20)
            api.getbotinterior.return_value = 0
            api.getbotsyncstate.return_value = "onfoot"
            api.getbottargetposition.return_value = None
            api.getvehicle.return_value = car
            api.getallvehicles.return_value = {}
            actions, transport = StoryActions(), StoryTransport()
            transport.remember(api)
            actions.parking_called = accepted
            actions.enter("enter_first")
            api.getallvehicles.return_value = {i: dict(car, vehicle_id=i) for i in range(17, 17 + count)}
            for _ in range(2):
                transport.enter(actions, api, "enter_first", None, {})
            if accepted and count == 1:
                api.setbotvehicle.assert_called_once_with(17, seat_id=0)
            else:
                api.setbotvehicle.assert_not_called()


class ParkingTests(unittest.TestCase):
    @patch("story_transport.time.monotonic")
    def test_exit_requires_stable_position_at_the_assigned_parking_spot(self, clock):
        for stage, name in (("leave_fuel", "pull_out"), ("enter_mine", "mine_park"),
                            ("return_final", "home_park")):
            with self.subTest(stage=stage):
                actions, transport, api = StoryActions(), StoryTransport(), Mock()
                actions.enter(stage)
                transport.car = (9, 101)
                api.getbotvehicle.return_value = dict(vehicle_id=9, seat_id=0)
                api.getbotinterior.return_value = 0
                api.getbotsyncstate.return_value = "vehicle"
                api.getbottargetposition.return_value = None
                x, y, z = tracks()[name]["points"][-1]
                for now, offset in ((0, 50), (2, 50), (4, 1), (5, 0), (5.9, 0)):
                    clock.return_value = now
                    api.getbotposition.return_value = (x + offset, y, z)
                    transport.exit(actions, api)
                    api.setbotvehicle.assert_not_called()
                clock.return_value = 6
                transport.exit(actions, api)
                transport.exit(actions, api)
                api.setbotvehicle.assert_called_once_with(0)


class EngineTests(unittest.TestCase):
    start = dict(o=1, t=7, h="Двигатель", s="Хотите завести двигатель?", b="Да")
    warning = dict(o=1, t=7, s=12, b=1, i="Двигатель автомобиля выключен", k="Продолжить")

    def setUp(self):
        self.api = Mock()
        self.api.session.connected = True
        self.api.getbotsyncstate.return_value = "vehicle"
        self.api.getbotvehicle.return_value = {"vehicle_id": 17, "seat_id": 0}
        self.transport = StoryTransport()
        self.transport.car = (17, 123)
        self.clock = self.enterContext(patch("story_transport.time.monotonic", return_value=10))

    def tick(self, stage="start_engine"):
        return self.transport.first_engine(self.api, stage)

    def test_button_instead_of_toggle_only_in_assigned_driver_seat(self):
        for seat in (dict(vehicle_id=17, seat_id=1), dict(vehicle_id=10, seat_id=0)):
            self.transport.observe_engine("start_engine", 65, self.start)
            self.api.getbotvehicle.return_value = seat
            self.tick()
        self.api.send_call_notification_response.assert_not_called()
        self.api.getbotvehicle.return_value = dict(vehicle_id=17, seat_id=0)
        self.tick()
        self.clock.return_value = 15
        self.transport.observe_engine("start_engine", 65, self.start)
        self.tick()
        self.tick("drive_shop")
        self.api.send_call_notification_response.assert_called_once_with(notification_type=7, button=1)
        self.api.sendchat.assert_not_called()

    def test_continue_warning_does_not_replace_engine_command(self):
        for i in range(3):
            self.transport.observe_engine("start_engine", 13, self.warning)
            self.tick()
            self.clock.return_value += 5
        self.api.send_notification_response.assert_called_once_with(
            c=13, notification_type=7, notification_s=12, button=1)
        self.api.sendchat.assert_called_once_with("/e")

    def test_close_replacement_expiry_and_quest_change(self):
        for data in ({"c": 1}, {"o": 0}, dict(self.start, s="Заглушить двигатель?")):
            self.transport.observe_engine("start_engine", 65, self.start)
            self.transport.observe_engine("start_engine", 65, data)
            self.tick()
        self.transport.observe_engine("parking", 65, self.start)
        self.tick()
        self.transport.observe_engine("enter_first", 65, self.start)
        self.tick()
        self.transport.observe_engine("start_engine", 65, self.start)
        self.clock.return_value = 21
        self.tick()
        self.api.send_call_notification_response.assert_not_called()

    def test_reject_other_prompts_and_unsafe_buttons(self):
        for change in (dict(t=True), dict(o=0), dict(b="Нет"), dict(price=1),
                       dict(s="Двигатель уже работает"), dict(s="Не надо завести двигатель")):
            self.assertIsNone(engine_prompt(65, dict(self.start, **change)))
        for change in (dict(s=-1), dict(b=None), dict(i="Заглушить двигатель?"), dict(k="Нет")):
            self.assertIsNone(engine_prompt(13, dict(self.warning, **change)))

    def test_uncertain_delivery_does_not_trigger_second_start(self):
        self.transport.observe_engine("start_engine", 65, self.start)
        self.api.send_call_notification_response.side_effect = TimeoutError
        self.assertIn("ошибка", self.tick())
        self.clock.return_value = 20
        self.assertIn("ошибка", self.tick("drive_shop"))
        self.api.sendchat.assert_not_called()
        self.api.send_call_notification_response.assert_called_once()


class KioskTeaTests(unittest.TestCase):
    def order(self, *events, cap=100):
        api = Mock()
        api.GetDialog.return_value = None
        run = KioskRun(story=True)
        actions = StoryActions({"food_client_choice": 8, "food_max_cost": cap})
        for event in events:
            run.receive(event)
        for _ in range(2):
            actions.tick_kiosk(api, run, {}, [], None, True)
        return api.setbotfood

    def test_compact_menu_and_live_list_precedence(self):
        compact = {"o": 1, "m": 30}
        self.order(compact).assert_called_once_with(32)
        tea = dict(name="Чай", price=30, id=77)
        self.order(compact, {"products": [tea]}).assert_called_once_with(77)
        self.order(compact, {"c": 1}).assert_not_called()
        self.order(compact, {"o": 0}).assert_not_called()
        self.order(compact, cap=29).assert_not_called()

    def test_unknown_format_balance_currency_and_ambiguous_id(self):
        tea = dict(name="Чай", price=30, id=77)
        for fields in (dict(m=True), dict(m=29), dict(m=100, items=[]), dict(m=100, extra=1),
                       dict(m=30, currency="BC"), dict(items=[tea, dict(tea, id=78)]),
                       dict(items=[dict(tea, price=80)]), dict(items=[dict(tea, disabled=True)])):
            self.order(dict(o=1, **fields)).assert_not_called()
