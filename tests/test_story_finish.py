"""Exercise the native RakSAMP award sequence without network or real inventory."""
import unittest
from unittest.mock import Mock, call

from story_finish import Finish


def reward(text):
    return dict(dialog_id=0, dialog_style=0, dialog_title="{E0584B}Награда", dialog_info=text,
                dialog_button1="Отлично", dialog_button2="")


GRANT = reward('Вы получили {FFFF00}награду{FFFFFF} за прохождение этапа обучения:\n\n1. Кейс "Бомжа"')
FINAL = reward("Вы получили награду за прохождение обучения:\n1. 17.000 рублей\n"
               "2. 6 ед. опыта\n3. Права категории B на 3 дня\n4. Купон x2 на 7 дней")
HOME = dict(o=1, pg=1, tab=1, cdata=[dict(id=k, n=1) for k in range(1, 5)])
MENU = dict(o=1, t=1, cs=2, cc=[dict(id=2, cot=1)], bc=500)
PREVIEW = dict(t=2, s=1, pr=[88], bc=500)
DEBIT = dict(t=3, s=1, cc=[dict(id=2, cot=0)])


class FinishTests(unittest.TestCase):
    def setUp(self):
        self.finish = Finish()
        self.api = Mock()
        self.api.is_connected.return_value = True
        self.api.GetDialog.return_value = GRANT
        self.api.getbotmoney.return_value = 800

    def tick(self, t=1):
        self.finish.tick(self.api, t)
        return self.finish.stage

    def home(self):
        self.finish.quest("exit_mine")
        self.finish.quest("return_final")
        self.finish.shown(*GRANT.values())
        self.assertEqual(self.tick(), "wait_prompt")
        self.finish.quest("gift")

    def menu(self):
        self.home()
        self.finish.ui(127, HOME, 0)
        self.assertEqual(self.tick(), "wait_card")
        self.finish.ui(127, dict(cmd=4, id=4, pg=1), 0)
        self.finish.ui(128, dict(o=1, tit="Сезонный билет гонщика"), 0)
        self.assertEqual(self.tick(), "wait_menu")

    def test_no_case_on_ordinary_shop_or_before_mine(self):
        self.finish.quest("return_first")
        self.finish.shown(*GRANT.values())
        self.finish.quest("gift")
        self.finish.ui(127, HOME, 0)
        self.finish.ui(73, MENU, 0)
        self.assertIsNone(self.tick())
        self.assertEqual(self.finish.snapshot(), {})
        self.api.CaseOpen.assert_not_called()
        self.api.session.send_json.assert_not_called()

    def test_stale_grant_never_answers_another_dialog(self):
        self.finish.quest("exit_mine")
        self.finish.quest("return_final")
        self.finish.shown(*GRANT.values())
        self.api.GetDialog.return_value = dict(GRANT, dialog_info="Купить кейс за BC?")
        self.assertEqual(self.tick(), "grant")
        self.api.SendDialogResponse.assert_not_called()

    def test_foreign_or_priced_card(self):
        self.home()
        page = dict(HOME, cdata=HOME["cdata"][:3] + [dict(id=4, n=1, price=1)])
        self.finish.ui(127, page, 0)
        self.assertEqual(self.tick(), "blocked")
        self.api.session.send_json.assert_not_called()

    def test_consumed_ambiguous_malformed_or_priced_case_never_opens(self):
        for rows in ([], [dict(id=2, cot=0)], [dict(id=2, cot=2)], [dict(id=2, cot=True)],
                     [dict(id=2, cot=1), dict(id=3, cot=1)], [dict(id=2, cot=1)] * 2,
                     [dict(id=2, cot=1, price=1)], [dict(id=2, cot=1, paid=True)]):
            with self.subTest(rows=rows):
                self.setUp()
                self.menu()
                self.finish.ui(73, dict(MENU, cc=rows), 1)
                self.assertEqual(self.tick(), "blocked")
                self.assertTrue(self.finish.active)
                self.api.CaseOpen.assert_not_called()

    def test_recheck_ownership_before_dispatch(self):
        self.menu()
        self.finish.ui(73, MENU, 0)
        self.finish.ui(73, DEBIT, 0)
        self.assertEqual(self.tick(), "blocked")
        self.api.CaseOpen.assert_not_called()

    def test_no_open_after_close_or_for_paid_menu(self):
        for data in (dict(MENU, cs=3), dict(MENU, currency="BC"), dict(MENU, price=5), {"c": 1}):
            with self.subTest(data=data):
                self.setUp()
                self.menu()
                self.finish.ui(73, MENU, 0)
                self.finish.ui(73, data, 0)
                self.assertEqual(self.tick(), "blocked")
                self.api.CaseOpen.assert_not_called()

    def test_synchronous_case_reply_does_not_repeat_open(self):
        self.menu()
        self.finish.ui(73, MENU, 1)
        def reply(*args, **kwargs):
            self.finish.ui(73, PREVIEW, 1)
            return True

        self.api.CaseOpen.side_effect = reply
        self.assertEqual(self.tick(), "collect")
        self.assertEqual(self.tick(), "wait_debit")
        self.assertEqual(self.tick(), "wait_debit")
        self.api.CaseOpen.assert_called_once()
        self.api.CaseCollectReward.assert_called_once_with([88])

    def test_changed_balance_or_preview_blocks_collection(self):
        for update in (dict(PREVIEW, bc=400), dict(PREVIEW, pr=[3]), dict(PREVIEW, pr=[88, 4])):
            with self.subTest(update=update):
                self.setUp()
                self.menu()
                self.finish.ui(73, MENU, 1)
                self.tick()
                self.finish.ui(73, PREVIEW, 2)
                self.finish.ui(73, update, 2)
                self.assertEqual(self.tick(), "blocked")
                self.api.CaseCollectReward.assert_not_called()

    def test_refused_submission_is_terminal(self):
        self.menu()
        self.api.CaseOpen.return_value = False
        self.finish.ui(73, MENU, 0)
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(self.tick(), "blocked")
        self.api.CaseOpen.assert_called_once()

    def test_new_task_blocks_pending_submission(self):
        self.menu()
        self.finish.ui(73, MENU, 0)
        self.finish.quest(None)
        self.finish.quest("gift")
        self.assertEqual(self.tick(), "blocked")
        self.api.CaseOpen.assert_not_called()

    def test_require_real_money_delta_and_ordered_notifications(self):
        def notice(text):
            self.finish.ui(13, dict(o=1, i=text), 6)

        self.menu()
        notice("Награды получены в «Добычу»")
        for data in (MENU, MENU, PREVIEW, PREVIEW, DEBIT, DEBIT):
            self.finish.ui(73, data, 1)
            self.tick()
        self.api.CaseOpen.assert_called_once_with(2, skip_animation=False)
        self.api.CaseCollectReward.assert_called_once_with([88])
        self.api.CaseMenuClose.assert_called_once()
        self.assertEqual(self.finish.report, {"owned_case_used": True})
        self.finish.ui(87, {"o": 1, "id": 3}, 2)
        self.assertEqual(self.tick(4), "hint")
        self.assertEqual(self.tick(5), "wait_final")
        self.assertEqual(self.api.session.send_json.call_args_list, [
            call(127, dict(cmd=4, pg=1, id=4), packet_name="interface_tutorial_gift"),
            call(128, dict(c=1), packet_name="interface_tutorial_gift_close"),
            call(87, dict(c=1), packet_name="interface_tutorial_hint_close"),
        ])
        self.finish.shown(*FINAL.values())
        self.api.GetDialog.return_value = FINAL
        self.assertEqual(self.tick(), "wait_credit")
        notice("Вы получили 496 рублей")
        self.assertNotIn("rubles", self.finish.snapshot())
        notice("Награды получены в «Добычу»")
        notice("Вы получили 17000 рублей")
        notice("{FFFFFF}Получен {85D359}3 {FFFFFF}уровень!")
        self.api.getbotmoney.return_value = 17800
        self.assertEqual(self.tick(), "wait_credit")
        self.api.getbotmoney.return_value = 17799
        for _ in range(2):
            notice("{FFFFFF}Получено {F7C626}6 {FFFFFF}ед. опыта")
        self.assertEqual(self.tick(), "wait_credit")
        self.api.getbotmoney.return_value = 17800
        self.assertTrue(self.finish.verify(self.api))
        self.assertEqual(self.tick(), "verified")
        self.assertEqual(self.finish.snapshot(), dict(stage="verified", owned_case_used=True,
                                                     rubles=17000, xp=6, level=3, verified_money_delta=17000,
                                                     award_rubles=17000, award_xp=6, license_days=3, coupon_days=7))
        self.assertEqual(self.api.SendDialogResponse.call_count, 2)
