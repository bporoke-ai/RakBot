import unittest

from autopumping import cbt2_transfer


class _Session:
    def __init__(self):
        self.json_packets = []

    def send_json(self, interface_id, data, packet_name=None):
        self.json_packets.append((interface_id, dict(data), packet_name))
        return True


class _API:
    def __init__(self, *, position=cbt2_transfer.ATM_POSITION, money=0, dialog=None):
        self.position = position
        self.money = money
        self.dialog = dialog
        self.moves = []
        self.interactions = []
        self.responses = []
        self.session = _Session()
        self.chat = []

    def getbotmoney(self):
        return self.money

    def sendchat(self, message):
        self.chat.append(message)

    def getbotposition(self):
        return self.position

    def getbottargetposition(self):
        return None

    def MoveToCoord(self, *args, **kwargs):
        self.moves.append((args, kwargs))
        return 7

    def pickup_interact(self, action):
        self.interactions.append(action)

    def GetDialog(self):
        return self.dialog

    def SendDialogResponse(self, **kwargs):
        self.responses.append(kwargs)
        return True


class CBT2MoneyTransferTests(unittest.TestCase):
    def test_only_exact_zbt2_endpoint_is_enabled(self):
        self.assertTrue(cbt2_transfer.CBT2MoneyTransfer(*cbt2_transfer.ZBT2_ENDPOINT).enabled)
        self.assertFalse(cbt2_transfer.CBT2MoneyTransfer("80.66.82.19", 7040).enabled)
        self.assertFalse(cbt2_transfer.CBT2MoneyTransfer("127.0.0.1", 7030).enabled)

    def test_transfer_amount_and_commission_buffer_are_fixed(self):
        self.assertEqual(cbt2_transfer.TRANSFER_AMOUNT, 888_888)
        self.assertGreater(cbt2_transfer.RUBLES_TO_CONVERT, 888_888)
        self.assertEqual(cbt2_transfer.DESTINATION_ACCOUNT, "1")
        self.assertGreater(cbt2_transfer.BC_TO_CONVERT, 888)

    def test_does_not_move_or_touch_atm_before_level_three(self):
        worker = cbt2_transfer.CBT2MoneyTransfer(*cbt2_transfer.ZBT2_ENDPOINT)
        api = _API(money=2_000_000)
        worker.tick(api, auth_state="authenticated", level=2, progression_state="done")
        self.assertEqual(worker.state, "wait_level3")
        self.assertEqual(api.moves, [])
        self.assertEqual(api.interactions, [])

    def test_exact_zbt2_atm_target_is_the_only_route(self):
        worker = cbt2_transfer.CBT2MoneyTransfer(*cbt2_transfer.ZBT2_ENDPOINT)
        api = _API(position=(-2600.0, 2010.0, 9.6), money=cbt2_transfer.RUBLES_TO_CONVERT)
        worker.tick(api, auth_state="authenticated", level=3, progression_state="done")
        self.assertEqual(worker.state, "walk_to_atm")
        self.assertEqual(api.moves[0][0], cbt2_transfer.ATM_POSITION)
        self.assertEqual(api.moves[0][1]["mode"], "walk")

    def test_uses_exact_transfer_amount_and_account_from_input_dialog(self):
        worker = cbt2_transfer.CBT2MoneyTransfer(*cbt2_transfer.ZBT2_ENDPOINT)
        worker.state = "transfer_amount"
        dialog = {
            "dialog_id": 41,
            "dialog_style": 1,
            "dialog_title": "Безналичный перевод",
            "dialog_info": "Укажите сумму перевода:",
            "dialog_button1": "Перевести",
            "dialog_button2": "Назад",
            "updated_at": 1,
        }
        api = _API(dialog=dialog)
        worker._transfer_submitted = False
        # Model the preceding account entry as accepted; only submit the fixed amount.
        worker.state = "transfer_amount"
        worker.tick(api, auth_state="authenticated", level=3, progression_state="done",
                    bc_balance=1000)
        self.assertEqual(api.responses, [{"r": 1, "text": str(cbt2_transfer.TRANSFER_AMOUNT)}])
        self.assertTrue(worker.snapshot()["transfer_submitted"])
        self.assertEqual(worker.state, "transfer_wait_result")

    def test_custom_bc_conversion_requires_observed_ui_and_is_sent_once(self):
        worker = cbt2_transfer.CBT2MoneyTransfer(*cbt2_transfer.ZBT2_ENDPOINT)
        api = _API(money=0)
        kwargs = dict(auth_state="authenticated", level=3, progression_state="done", bc_balance=10_000)

        worker.tick(api, **kwargs)
        self.assertEqual(worker.state, "currency_open_wait")
        self.assertEqual(api.chat, ["/donate"])
        worker.on_interface(127, {"o": 1, "pg": 1, "bc": 10_000})
        worker._next_action_at = 0
        worker.tick(api, **kwargs)
        self.assertEqual(worker.state, "currency_page_wait")
        # ZBT2 has also been observed to ACK cmd=3 without echoing pg.
        worker.on_interface(127, {"o": 1, "cmd": 3, "bc": 10_000})
        worker._next_action_at = 0
        worker.tick(api, **kwargs)
        self.assertEqual(worker.state, "currency_offer_wait")
        self.assertEqual(api.session.json_packets[-1], (
            127, {"cmd": 4, "id": 16, "pg": 7}, "interface_currency_custom_offer"
        ))

        worker._next_action_at = 0
        worker.tick(api, **kwargs)
        self.assertFalse(worker._conversion_sent)
        self.assertEqual(len(api.session.json_packets), 2)
        worker.on_interface(108, {"o": 1})
        worker._next_action_at = 0
        worker.tick(api, **kwargs)
        self.assertTrue(worker._conversion_sent)
        self.assertEqual(worker.state, "currency_conversion_wait")
        self.assertEqual(api.session.json_packets[-1], (
            108,
            {"b": 1, "spec": 4, "value": cbt2_transfer.CONVERSION_RUBLES},
            "interface_currency_custom_conversion",
        ))
        self.assertEqual(sum(packet[0] == 108 for packet in api.session.json_packets), 1)

    def test_conversion_is_not_confirmed_until_bc_cash_and_success_dialog_change(self):
        worker = cbt2_transfer.CBT2MoneyTransfer(*cbt2_transfer.ZBT2_ENDPOINT)
        api = _API(money=0)
        worker.state = "currency_offer_wait"
        worker._donate_open = True
        worker._custom_amount_dialog_seen = True
        worker._conversion_bc_before = 10_000
        worker._conversion_cash_before = 0
        worker._next_action_at = 0
        kwargs = dict(auth_state="authenticated", level=3, progression_state="done", bc_balance=10_000)
        worker.tick(api, **kwargs)

        api.money = cbt2_transfer.CONVERSION_RUBLES
        worker.on_interface(127, {
            "o": 1, "pg": 7, "bc": 10_000 - cbt2_transfer.BC_TO_CONVERT
        })
        worker._next_action_at = 0
        worker.tick(api, **kwargs)
        self.assertEqual(worker.state, "currency_conversion_wait")
        self.assertTrue(worker._conversion_cash_confirmed)
        self.assertTrue(worker._conversion_bc_confirmed)

        worker.on_interface(128, {"o": 1})
        worker._next_action_at = 0
        worker.tick(api, **kwargs)
        self.assertEqual(worker.state, "move_atm")
        self.assertFalse(worker.failed_reason)

    def test_wrong_endpoint_cannot_run_even_with_enough_cash(self):
        worker = cbt2_transfer.CBT2MoneyTransfer("80.66.82.19", 7040)
        api = _API(money=2_000_000)
        worker.tick(api, auth_state="authenticated", level=3, progression_state="done")
        self.assertEqual(worker.state, "disabled")
        self.assertFalse(api.moves)


if __name__ == "__main__":
    unittest.main()
