import unittest
from unittest.mock import Mock, patch
from importlib.util import find_spec

from promo import CODE, POST_TRAINING_SCENE_WINDOW, PromoRun


class Game:
    def __init__(self):
        self.dialog = None
        self.dialog_stamp = 0
        self.actions = []
        self.session = self

    def show(self, style, title, info, yes="", no=""):
        self.dialog_stamp += 1
        self.dialog = {
            "dialog_id": 0, "dialog_style": style, "updated_at": self.dialog_stamp,
            "dialog_title": title, "dialog_info": info, "dialog_button1": yes, "dialog_button2": no,
        }

    def GetDialog(self):
        return self.dialog

    def sendchat(self, message):
        self.actions.append(message)

    def SendDialogResponse(self, *, r, l, i):
        self.actions.append(("dialog", r, l, i))
        return True

    def send_rpc_spawn(self):
        self.actions.append("spawn")

    def send_json(self, interface, data, *, packet_name=None):
        self.actions.append((interface, data))
        return True


class PromoTest(unittest.TestCase):
    def setUp(self):
        self.run = PromoRun()
        self.api = Game()
        self.run.start("0123456789abcdef")

    def tick(self, spawned=True, training=False):
        self.run.tick(self.api, spawned=spawned, training_active=training)

    def ui(self, interface, **data):
        self.run.on_ui(interface, data)
        self.tick()
        self.flush_ui()

    def flush_ui(self):
        if self.run.pending_ui:
            with patch("promo.time.monotonic", return_value=self.run.pending_ui[0]):
                self.tick()

    def complete_training(self):
        self.tick(training=True)
        self.assertEqual(self.api.actions[-1], "/stopq")
        self.api.show(0, "Прекратить обучение?", "После выхода вас перенесёт на вокзал.", "Да", "Нет")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 0, ""))
        self.run.on_server_chat("{FFFF00}| {ffffff}Прохождение пролога прекращено.")
        self.run.on_training_spawn_grant(2)
        self.tick()
        self.ui(39, t=4)
        self.assertNotIn("/promo", self.api.actions)
        with patch("promo.time.monotonic", return_value=self.run.quest_chat_at + POST_TRAINING_SCENE_WINDOW):
            self.tick()
        self.assertEqual(self.api.actions[-1], "/promo")

    def activate_promo(self):
        self.complete_training()
        self.api.show(4, "{FF0000}Промокод", "#1 {FFFFFF}Активировать промокод\tнажмите")
        self.tick()
        self.api.show(1, "Промокод", "Введите промокод для того чтобы получить приз:")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 0, CODE))
        self.api.show(0, "BLACK RUSSIA | Активация промокода",
                      "Вы успешно активировали промокод {FFFF00}#NGRSK.")
        self.tick()
        self.assertNotIn("/reward", self.api.actions)
        with patch("promo.time.monotonic", return_value=self.run.reward_ready_at):
            self.tick()
        self.assertEqual(self.api.actions[-2:], [("dialog", 1, 0, ""), "/reward"])

    def claim_case(self):
        self.activate_promo()
        self.ui(74, o=1, pr=[{"id": 789, "el": 1156, "td": 11, "st": 1},
                             {"id": 712, "el": 43, "td": 4, "st": 1}])
        self.assertEqual(self.api.actions[-1], (74, {"id": 712, "s": 2, "t": 4}))
        self.ui(74, id=999, s=2, t=4)
        self.assertEqual(self.run.step, "reward_preview")
        self.ui(74, id=712, s=2, t=4)
        self.assertEqual(self.api.actions[-1], (74, {"id": 712, "s": 1, "t": 4}))
        self.ui(74, id=712, s=1, t=4)
        self.assertEqual(self.api.actions[-1], (74, {"t": 3}))

    def test_skips_the_cinematic_before_sending_stopq(self):
        self.run.on_cinematic_started()
        self.tick(spawned=False, training=True)
        self.tick(training=True)
        self.assertEqual(self.api.actions, [])
        self.assertEqual(self.run.step, "cinematic")
        self.api.send_json(76, {"t": 1})
        self.run.on_cinematic_skipped()
        self.tick(training=True)
        self.assertEqual(self.api.actions, [(76, {"t": 1})])
        with patch("promo.time.monotonic", return_value=self.run.cinematic_closed_at + 1.5):
            self.tick(training=True)
        self.assertEqual(self.api.actions, [(76, {"t": 1}), "/stopq"])

    def test_lost_first_command_and_two_dialogs(self):
        self.tick(training=True)
        with patch("promo.open_quest_menu") as button:
            with patch("promo.time.monotonic", return_value=self.run.stopq_retry_at):
                self.tick()
                self.tick()
            button.assert_called_once_with(self.api)
        self.assertEqual(self.api.actions, ["/stopq"])
        self.api.show(2, "Обучение", "Продолжить\nПрекратить обучение")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 1, "Прекратить обучение"))
        self.api.show(0, "BLACK RUSSIA | Прекратить обучение?", "", "Да", "Нет")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 0, ""))
        with patch("promo.time.monotonic", return_value=self.run.stopq_retry_at + 1):
            self.tick()
        self.assertEqual(len(self.api.actions), 3)

    @unittest.skipUnless(find_spec("samp"), "Requires PyRakBR")
    def test_quest_button_matches_capture_when_command_is_ignored(self):
        self.api.connected = True
        self.api._sender = Mock()
        self.tick(training=True)
        self.assertEqual(self.api.actions, ["/stopq"])
        self.api._sender.send.assert_not_called()
        with patch("promo.time.monotonic", return_value=self.run.stopq_retry_at):
            self.tick()
            self.tick()
        self.api._sender.send.assert_called_once_with(
            bytes.fromhex("0b9df1407000000030"), rpc_name="picked_up_interact")
        self.api.show(2, "Управление заданием", "1. Назад\n2. Прекратить прохождение")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 1, "2. Прекратить прохождение"))
        self.assertNotIn("/promo", self.api.actions)

    def test_limit_and_unrelated_dialog(self):
        self.tick(training=True)
        self.api.show(0, "Удалить?", "", "Да", "Нет")
        for offset in (4, 8, 12, 16):
            with patch("promo.time.monotonic", return_value=self.run.deadline - 15 + offset):
                self.tick()
        self.assertEqual(self.api.actions, ["/stopq"])
        self.assertIn("ID 0", self.run.snapshot["error"])

    def test_sends_stopq_even_if_the_initial_quest_signal_is_missing(self):
        self.tick()
        self.assertEqual(self.run.step, "quest_ready")
        with patch("promo.time.monotonic", return_value=self.run.deadline + 1):
            self.tick()
        self.assertEqual(self.api.actions, ["/stopq"])

    def test_opens_and_collects_the_captured_promo_case(self):
        self.claim_case()
        self.ui(73, o=1, t=1, cs=42, cc=[{"id": 43, "cot": 1}])
        self.assertEqual(self.api.actions[-1], (73, {"cs": 43, "t": 1}))
        self.ui(73, t=1, cb=[])
        self.assertEqual(self.api.actions[-1], (73, {"cs": 43, "t": 2, "type": 1}))
        self.ui(73, s=1, t=2, pr=[9])
        self.assertFalse(self.run.snapshot["collected"])
        self.assertEqual(self.api.actions[-1], (73, {"bt1": [9], "t": 3}))
        self.ui(73, s=1, t=3)
        self.ui(127, o=1)
        self.assertFalse(self.run.active)
        self.assertEqual(self.api.actions[-2:], [(73, {"d": 1, "t": 4}), (127, {"c": 1})])
        self.assertEqual(self.run.snapshot["status"], "ok")
        self.assertEqual(self.run.snapshot["rewards"],
                         [{"award_id": 9, "name": "ИГРУШКА КОСМОНАВТ X5", "count": 5}])

    def test_does_not_open_a_paid_case(self):
        self.claim_case()
        self.ui(73, o=1, t=1, cc=[{"id": 43, "cot": 0}])
        self.assertEqual(self.run.snapshot["status"], "error")
        self.assertEqual(self.api.actions[-1], (74, {"t": 3}))

    def test_waits_for_a_promo_confirmation_before_opening_rewards(self):
        self.complete_training()
        self.api.show(4, "Промокод", "#1 Активировать промокод")
        self.tick()
        self.api.show(1, "Промокод", "Введите промокод для того чтобы получить приз:")
        self.tick()
        with patch("promo.time.monotonic", return_value=self.run.deadline + 1):
            self.tick()
        self.assertNotIn("/reward", self.api.actions)
        self.assertEqual(self.run.snapshot["step"], "promo_confirm")
        self.assertEqual(self.run.snapshot["status"], "error")

    def test_does_not_collect_unrelated_case_or_accessories(self):
        self.activate_promo()
        self.ui(74, pr=[{"id": 789, "el": 1156, "td": 11, "st": 1},
                        {"id": 553, "el": 44, "td": 4, "st": 1}])
        self.assertEqual(self.run.snapshot["status"], "error")
        self.assertEqual(self.api.actions[-1], "/reward")

    def test_waits_for_exact_chat_confirmation_even_after_spawn_and_100_hp(self):
        self.tick(training=True)
        self.api.show(0, "Прекратить обучение?", "", "Да", "Нет")
        self.tick()
        self.run.on_ui(39, {"c": 1})
        self.run.on_training_health(100)
        self.run.on_training_spawn_grant(2)
        self.run.on_training_spawn_grant(2)
        self.run.on_server_chat("Чужое задание завершено.")
        self.tick()
        self.assertEqual(self.api.actions.count("spawn"), 1)
        self.ui(39, t=4)
        self.assertNotIn("/promo", self.api.actions)
        self.run.on_server_chat("{FFFF00}| {ffffff}Прохождение пролога прекращено.")
        self.tick()
        self.assertNotIn("/promo", self.api.actions)
        with patch("promo.time.monotonic", return_value=self.run.quest_chat_at + POST_TRAINING_SCENE_WINDOW):
            self.tick()
        self.assertEqual(self.api.actions[-1], "/promo")

    def test_selects_the_captured_quest_row_then_confirms_yes(self):
        self.tick(training=True)
        self.api.show(2, "Управление заданием",
                      "1. Перезапустить задание с конт. точки\n2. {E0584B}Прекратить прохождение")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 1, "2. Прекратить прохождение"))
        self.api.show(0, "Прекратить обучение", "", "Да", "Нет")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 0, ""))
        self.assertNotIn("/promo", self.api.actions)

    def test_missing_quest_end_message_blocks_promo(self):
        self.tick(training=True)
        self.api.show(0, "Прекратить обучение?", "", "Да", "Нет")
        self.tick()
        with patch("promo.time.monotonic", return_value=self.run.deadline + 1):
            self.tick()
        self.assertNotIn("/promo", self.api.actions)
        self.assertEqual(self.run.snapshot["status"], "error")
        self.assertIn("В чате", self.run.snapshot["error"])

    def test_waits_through_the_second_cinematic_after_the_prologue(self):
        self.tick(training=True)
        self.api.show(0, "Прекратить обучение?", "Вы действительно хотите прекратить обучение?",
                      "Прекратить", "Вернуться в обучение")
        self.tick()
        self.run.on_server_chat("Прохождение пролога прекращено.")
        self.run.on_training_spawn_grant(2)
        self.tick()
        self.ui(39, t=4)
        self.run.on_cinematic_started()
        with patch("promo.time.monotonic", return_value=self.run.quest_chat_at + POST_TRAINING_SCENE_WINDOW):
            self.tick()
            self.assertNotIn("/promo", self.api.actions)
            self.api.send_json(76, {"t": 1})
            self.run.on_cinematic_skipped()
            self.tick()
            self.assertNotIn("/promo", self.api.actions)
        with patch("promo.time.monotonic", return_value=self.run.cinematic_closed_at + 0.5):
            self.tick()
        self.assertEqual(self.api.actions[-2:], [(76, {"t": 1}), "/promo"])

    def test_closes_thanks_popup_before_reward_command(self):
        self.complete_training()
        self.api.show(4, "Промокод", "#1 Активировать промокод")
        self.tick()
        self.api.show(1, "Промокод", "Введите промокод для того чтобы получить приз:")
        self.tick()
        self.ui(31, o=1, h="ПОЗДРАВЛЯЕМ!", m="Спасибо за активацию!")
        self.assertNotIn((31, {"c": 1}), self.api.actions)
        self.api.show(0, "BLACK RUSSIA | Активация промокода",
                      "Вы успешно активировали промокод #NGRSK.")
        self.tick()
        self.assertEqual(self.api.actions[-2:], [("dialog", 1, 0, ""), (31, {"c": 1})])
        self.assertNotIn("/reward", self.api.actions)
        with patch("promo.time.monotonic", return_value=self.run.reward_ready_at):
            self.tick()
        self.assertEqual(self.api.actions[-1], "/reward")

    def test_promo_retry_then_branded_menu(self):
        self.complete_training()
        with patch("promo.time.monotonic", return_value=self.run.promo_retry_at):
            self.tick()
            self.tick()
        self.assertEqual(self.api.actions.count("/promo"), 2)
        self.api.show(4, "BLACK RUSSIA | Промокоды", "#1 Активировать  промокод")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 0, "#1 Активировать  промокод"))
        self.api.show(1, "Активация промокода", "Введите ваш промокод")
        self.tick()
        self.tick()
        self.assertEqual(self.api.actions.count(("dialog", 1, 0, CODE)), 1)

    def test_promo_opens_input_directly(self):
        self.complete_training()
        self.api.show(1, "Промокод", "Введите промокод:")
        self.tick()
        self.assertEqual(self.api.actions[-1], ("dialog", 1, 0, CODE))
        self.assertEqual(self.run.step, "promo_confirm")

    def test_other_input_blocks_promo_retry(self):
        self.complete_training()
        self.api.show(1, "Регистрация", "Введите пароль")
        with patch("promo.time.monotonic", return_value=self.run.promo_retry_at):
            self.tick()
        with patch("promo.time.monotonic", return_value=self.run.deadline + 1):
            self.tick()
        self.assertIn("ID 0", self.run.snapshot["error"])
        self.assertEqual(self.api.actions.count("/promo"), 1)
        self.assertNotIn(("dialog", 1, 0, CODE), self.api.actions)

    def test_missing_preview_claims_once_and_waits_for_matching_id(self):
        self.activate_promo()
        self.ui(74, o=1, pr=[{"id": 712, "el": 43, "td": 4, "st": 1}])
        with patch("promo.time.monotonic", return_value=self.run.claim_after):
            self.tick()
            self.flush_ui()
            self.ui(74, id=712, s=2, t=4)
            self.ui(74, id=999, s=1, t=4)
            self.assertEqual(self.run.step, "reward_claim")
            self.ui(74, id=712, s=1, t=4)
        self.assertEqual(self.api.actions.count((74, {"t": 4, "id": 712, "s": 1})), 1)
        self.assertEqual(self.api.actions[-1], (74, {"t": 3}))

    def test_early_claim_ack_does_not_repeat_claim(self):
        self.activate_promo()
        self.ui(74, o=1, pr=[{"id": 712, "el": 43, "td": 4, "st": 1}])
        self.ui(74, id=712, s=1, t=4)
        self.assertNotIn((74, {"t": 4, "id": 712, "s": 1}), self.api.actions)
        self.assertEqual(self.api.actions[-1], (74, {"t": 3}))

    def test_pcap_delay_and_late_grant_cancel_pending_claim(self):
        self.activate_promo()
        with patch("promo.time.monotonic", return_value=self.run.deadline - 14) as clock:
            self.run.on_ui(74, {"pr": {"id": "712", "el": 43, "td": 4, "st": 1}})
            self.tick()
            clock.return_value += 1
            self.tick()
            self.assertEqual(self.api.actions[-1], "/reward")
            clock.return_value += 0.07
            self.tick()
            self.assertEqual(self.api.actions[-1], (74, {"id": 712, "s": 2, "t": 4}))
            clock.return_value += 3
            self.tick()
            self.ui(74, id=712, s=1, t=4)
            self.assertEqual(self.api.actions[-1], (74, {"t": 3}))
            self.assertNotIn((74, {"id": 712, "s": 1, "t": 4}), self.api.actions)

    def test_cbt2_prize_objects(self):
        self.claim_case()
        self.ui(73, o=1, t=1, cc=[{"id": 43, "cot": 1}])
        self.ui(73, t=1, cb=[])
        self.ui(73, s=1, t=2, pr=[{"awardId": "9"}])
        self.assertEqual(self.api.actions[-1], (73, {"bt1": [9], "t": 3}))

    def test_casedonate_once_after_silent_reward_menu(self):
        self.claim_case()
        with patch("promo.time.monotonic", return_value=self.run.case_command_at) as clock:
            self.tick()
            self.assertEqual(self.api.actions[-1], (74, {"c": 1}))
            clock.return_value += 0.5
            self.tick()
            self.tick()
            self.assertEqual(self.api.actions.count("/casedonate"), 1)
            self.ui(73, o=1)
            self.ui(73, cc=[{"id": "43", "cot": "1"}])
            self.assertEqual(self.api.actions[-1], (73, {"cs": 43, "t": 1}))

    def test_casedonate_does_not_close_already_closed_rewards(self):
        self.claim_case()
        self.ui(74, c=1)
        with patch("promo.time.monotonic", return_value=self.run.case_command_at):
            self.tick()
        self.assertEqual(self.api.actions[-1], "/casedonate")
        self.assertNotIn((74, {"c": 1}), self.api.actions)

    def test_late_case_list_cancels_command(self):
        self.claim_case()
        with patch("promo.time.monotonic", return_value=self.run.case_command_at):
            self.ui(73, cc=[{"id": 43, "cot": 1}])
        self.assertNotIn("/casedonate", self.api.actions)
        self.assertEqual(self.run.step, "case_selected")

    @unittest.skipUnless(find_spec("samp"), "Requires PyRakBR")
    def test_reward_to_case_wire_delivery_matches_capture(self):
        from samp.sender import PacketSender
        from samp.session import SampSession
        self.activate_promo()
        session = Mock(connected=True)
        session._sender = PacketSender(session)
        session.send_json = SampSession.send_json.__get__(session)
        self.api.session = session
        self.ui(74, o=1, pr=[{"id": 8322507, "el": 43, "td": 4, "st": 1}])
        self.ui(74, id=8322507, s=2, t=4)
        self.ui(74, id=8322507, s=1, t=4)
        packets = session.protocol.send_with_header.call_args_list
        self.assertEqual([call.args[1] for call in packets], [2, 2, 2])
        self.assertEqual(packets[-1].args[0], bytes.fromhex("1b4a00070000007b2274223a337d"))
        self.ui(74, c=1)
        self.ui(73, o=1, t=1, cc=[{"id": 43, "cot": 1}])
        self.assertEqual(self.run.step, "case_selected")
        self.assertNotIn("/casedonate", self.api.actions)

    def test_donate_navigation_waits_for_free_case(self):
        self.claim_case()
        self.ui(74, c=1)
        with patch("promo.time.monotonic", return_value=self.run.case_command_at) as clock:
            self.tick()
            clock.return_value += 3
            self.tick()
            self.assertEqual(self.api.actions[-1], "/donate")
            self.ui(127, o=1)
            clock.return_value += 0.4
            self.tick()
            self.assertEqual(self.api.actions[-1], (127, {"c": 3}))
            self.ui(127, c=1)
            clock.return_value += 0.15
            self.ui(73, o=1, cc=[{"id": 43, "cot": 1}])
            self.assertEqual(self.api.actions[-1], (73, {"cs": 43, "t": 1}))
            self.ui(73, t=1, cs=43)
            self.assertEqual(self.api.actions.count((73, {"cs": 43, "t": 2, "type": 1})), 1)
            self.assertNotIn((73, {"t": 1}), self.api.actions)

    def test_silent_shop_requests_list_once_without_spending(self):
        self.claim_case()
        self.ui(74, c=1)
        with patch("promo.time.monotonic", return_value=self.run.case_command_at) as clock:
            for _ in range(3):
                self.tick()
                clock.return_value += 3
            self.tick()
            self.assertEqual(self.api.actions.count((73, {"t": 1})), 1)
            self.ui(73, cc=[{"id": 43, "cot": 0}])
            self.assertEqual(self.run.snapshot["status"], "error")
            self.assertEqual(self.api.actions[-1], (73, {"t": 1}))
