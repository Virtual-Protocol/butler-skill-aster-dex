"""`scripts/venue.py`: what a duty wallet holds at Aster, and closing it out, with no network."""
import contextlib
import io
import json
import os
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parent / "scripts"))
sys.path.insert(0, str(HERE))
import aster  # noqa: E402
import aster_sign as s  # noqa: E402
import venue  # noqa: E402
import test_portfolio as rig  # noqa: E402

DUTY = rig.WALLET
SOLANA = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
LONG = {"symbol": "BTCUSDT", "positionAmt": "0.005", "entryPrice": "98000", "markPrice": "100000",
        "unRealizedProfit": "10", "liquidationPrice": "80000", "leverage": "5", "marginType": "isolated",
        "isolatedWallet": "100", "positionSide": "BOTH", "notional": "500"}


class VenueTest(rig.AsterTest):
    def setUp(self):
        super().setUp()
        self.fake.cash("0")
        os.environ["BEVO_SIGNER_ADDRESS"] = s.checksum(DUTY)
        self.addCleanup(lambda: os.environ.pop("BEVO_SIGNER_ADDRESS", None))

    def position(self):
        self.fake.positions = [dict(LONG)]

    def resting(self):
        self.fake.orders = [dict(rig.LIMIT_ORDER), dict(rig.STOP_ORDER, side="SELL")]

    def cli(self, *argv, address=DUTY):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = venue.main([*argv, "--walletid", "w1", "--address", address, "--json"])
        return code, json.loads(out.getvalue()) if out.getvalue() else None

    def paths(self):
        return [(m, p) for m, p, _, _ in self.fake.calls]

    def empty(self, report):
        return (report["readable"] and not report["positions"] and not report["orders"]
                and report["freeUsd"] < 0.01 and report["inTransitUsd"] < 0.01)


class SolanaWalletTest(VenueTest):
    def test_a_duty_s_solana_wallet_is_empty_and_never_blocks_a_delete(self):
        code, got = self.cli("precheck", address=SOLANA)
        self.assertEqual((code, self.empty(got)), (0, True))
        code, got = self.cli("withdraw", "--all", address=SOLANA)
        self.assertEqual((code, got["mode"], got["moved"], got["pending"], got["kept"]), (0, "all", [], [], []))
        self.assertEqual((self.fake.calls, self.vault.calls, self.butler.calls), ([], [], []))


class PrecheckTest(VenueTest):
    def test_a_wallet_with_no_approved_key_is_readable_and_empty(self):
        for agent in (None, {**rig.AGENT, "approved": False}):
            self.vault.agent = agent
            code, got = self.cli("precheck")
            self.assertEqual((code, got["venue"], self.empty(got)), (0, "aster-dex", True))
        self.assertEqual(self.fake.calls, [])

    def test_an_account_aster_has_seen_no_deposit_for_is_empty(self):
        self.fake.fail["/fapi/v3/account"] = rig.NOT_DEPOSITED
        _, got = self.cli("precheck")
        self.assertTrue(self.empty(got))
        self.assertNotIn("held", got)

    def test_it_lists_what_the_account_holds_and_changes_nothing(self):
        self.fake.cash("250.456")
        self.position()
        self.resting()
        _, got = self.cli("precheck")
        self.assertEqual(set(got), {"venue", "readable", "reason", "freeUsd", "inTransitUsd", "positions", "orders"})
        self.assertEqual((got["readable"], got["reason"], got["freeUsd"], got["inTransitUsd"]), (True, None, 250.346, 0))
        self.assertEqual(got["positions"], [{"key": "BTCUSDT", "title": "BTCUSDT long 0.005", "valueUsd": 100.0,
                                             "closable": True}])
        self.assertEqual(got["orders"], [{"key": "11", "title": "limit buy 0.002 BTCUSDT at 90000", "reservedUsd": None},
                                         {"key": "12", "title": "stop loss sell whole position BTCUSDT at 110000",
                                          "reservedUsd": None}])
        self.assertEqual({m for m, _ in self.paths()}, {"GET"})
        self.assertTrue(all(t <= venue.portfolio.TIMEOUT for *_, t in self.fake.calls))
        self.assertEqual((self.butler.calls, [c for c, _ in self.vault.calls]), ([], ["read"]))

    def test_no_more_than_aster_s_fee_is_held_and_does_not_block(self):
        for cash in ("0.11", "0.05"):
            self.fake.cash(cash)
            _, got = self.cli("precheck")
            self.assertTrue(self.empty(got))
            self.assertEqual(got["held"], [{"key": "dust", "title": venue.DUST_TITLE, "valueUsd": float(cash)}])
        self.fake.cash("0.004")
        _, got = self.cli("precheck")
        self.assertEqual((self.empty(got), "held" in got), (True, False))

    def test_an_account_that_cannot_be_read_is_unreadable_never_empty(self):
        self.fake.fail["/fapi/v3/account"] = aster.ApiError(-2015, "Invalid API-key, IP, or permissions for action", 401)
        _, got = self.cli("precheck")
        self.assertEqual((got["readable"], got["positions"]), (False, []))
        self.assertIn("NO_CREDENTIAL", got["reason"])
        del self.fake.fail["/fapi/v3/account"]
        self.fake.cash("5")
        self.fake.fail["/aster-chain/v3/withdraw/estimateFee"] = aster.Refused("cannot reach Aster")
        code, got = self.cli("precheck")
        self.assertEqual((code, got["readable"]), (0, False))
        self.vault.state = "pending"
        aster._CREDS.clear()
        self.assertFalse(self.cli("precheck")[1]["readable"])
        aster._vault = lambda *a, **k: (_ for _ in ()).throw(aster.Refused("no vault here"))
        self.assertFalse(self.cli("precheck")[1]["readable"])

    def test_precheck_never_fails_even_on_bad_arguments_or_a_crash(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = venue.main(["precheck", "--address", "nope", "--json"])
        self.assertEqual((code, json.loads(out.getvalue())["readable"]), (0, False))
        self.fake.positions = [{**LONG, "leverage": "x"}]
        code, got = self.cli("precheck")
        self.assertEqual((code, got["readable"]), (0, False))

    def test_too_many_rows_is_unreadable(self):
        self.fake.orders = [dict(rig.LIMIT_ORDER, orderId=i) for i in range(venue.ROWS_MAX + 1)]
        _, got = self.cli("precheck")
        self.assertEqual((got["readable"], got["reason"]), (False, "too many positions or orders to list"))


class WithdrawTest(VenueTest):
    def test_all_cancels_then_closes_then_sends_the_cash_to_the_wallet(self):
        self.fake.cash("250.456")
        self.position()
        self.resting()
        code, got = self.cli("withdraw", "--all")
        self.assertEqual((code, got["venue"], got["mode"], got["kept"], got["pending"]), (0, "aster-dex", "all", [], []))
        self.assertTrue(aster.IN_DUTY)
        self.assertEqual(self.fake.orders, [])
        calls = self.paths()
        cancels = [i for i, c in enumerate(calls) if c == ("DELETE", "/fapi/v3/order")]
        close = calls.index(("POST", "/fapi/v3/order"))
        sent = calls.index(("POST", "/aster-chain/v3/perp/user-withdraw"))
        self.assertEqual(len(cancels), 2)
        self.assertLess(max(cancels), close)
        self.assertLess(close, sent)
        order = self.fake.posts("/fapi/v3/order")[0][2]
        self.assertEqual((order["side"], order["quantity"], order["reduceOnly"], order["timeInForce"], order["price"]),
                         ("SELL", "0.005", "true", "IOC", "95000"))
        withdrawal = self.fake.withdrawals[0]
        self.assertEqual((withdrawal["amount"], withdrawal["fee"], withdrawal["receiver"], withdrawal["chainId"],
                          withdrawal["asset"], withdrawal["user"]),
                         ("250.456", "0.11", s.checksum(DUTY), "56", "USDT", s.checksum(DUTY)))
        self.assertEqual(got["moved"], [{"key": "BTCUSDT", "title": "closed BTCUSDT long 0.005", "valueUsd": 100.0,
                                         "txHash": None},
                                        {"key": "cash", "title": venue.CASH_TITLE, "valueUsd": 250.346,
                                         "txHash": "0x" + "ab" * 32}])

    def test_the_duty_wallet_signs_both_by_itself_and_the_vault_is_never_written(self):
        self.fake.cash("50")
        self.cli("withdraw", "--cash")
        signed = [c for c in self.butler.calls if c[:2] == ["bevo-wallet", "sign-typed-data"]]
        self.assertEqual(len(signed), 2)
        self.assertTrue(all("--auto-execute" in c for c in signed))
        self.assertEqual([c for c, _ in self.vault.calls], ["read"])

    def test_cash_keeps_positions_open_and_still_cancels_orders(self):
        self.fake.cash("50")
        self.position()
        self.resting()
        _, got = self.cli("withdraw", "--cash")
        self.assertEqual([(r["key"], r["reason"], r["valueUsd"]) for r in got["kept"]],
                         [("BTCUSDT", "position_kept", 100.0)])
        self.assertEqual((self.fake.posts("/fapi/v3/order"), self.fake.orders), ([], []))
        self.assertEqual(self.fake.positions, [LONG])
        self.assertEqual([r["key"] for r in got["moved"]], ["cash"])

    def test_a_close_nobody_fills_is_kept(self):
        self.fake.cash("0")
        self.position()
        self.fake.fills = False
        _, got = self.cli("withdraw", "--all")
        self.assertEqual([(r["key"], r["reason"]) for r in got["kept"]], [("BTCUSDT", "close_failed")])
        self.assertIn("nothing filled within 5%", got["kept"][0]["title"])

    def test_past_the_budget_positions_are_left_for_the_next_run(self):
        self.position()
        clock = iter([0, venue.BUDGET + 1])
        got = venue.withdraw(DUTY, True, now=lambda: next(clock))
        self.assertEqual([r["key"] for r in got["pending"]], ["BTCUSDT"])
        self.assertEqual(self.fake.posts("/fapi/v3/order"), [])

    def test_a_card_in_place_of_either_signature_moves_nothing(self):
        for signs in (0, 1):
            self.fake.calls.clear()
            self.butler.signs = signs
            self.fake.cash("50")
            _, got = self.cli("withdraw", "--all")
            self.assertEqual([(r["key"], r["reason"], r["valueUsd"]) for r in got["kept"]], [("cash", "refused", 49.89)])
            self.assertIn("did not sign by itself", got["kept"][0]["title"])
            self.assertEqual((got["moved"], self.fake.posts("/aster-chain/v3/perp/user-withdraw")), ([], []))

    def test_a_second_signature_that_does_not_come_at_once_is_not_waited_for(self):
        waits = []
        aster._sign_now = lambda *args, wait_s=aster.CARD_WAIT_S, **kwargs: waits.append(wait_s)
        self.fake.cash("50")
        _, got = self.cli("withdraw", "--cash")
        self.assertEqual((waits, [r["reason"] for r in got["kept"]]), ([0], ["refused"]))

    def test_nothing_there_and_dust_do_nothing(self):
        _, got = self.cli("withdraw", "--all")
        self.assertEqual((got["moved"], got["pending"], got["kept"]), ([], [], []))
        self.fake.cash("0.11")
        _, got = self.cli("withdraw", "--all")
        self.assertEqual([(r["key"], r["reason"], r["valueUsd"]) for r in got["kept"]], [("dust", "below_minimum", 0.11)])
        self.assertEqual((self.fake.posts("/aster-chain/v3/perp/user-withdraw"), self.butler.calls), ([], []))

    def test_no_approved_key_or_no_deposit_does_nothing(self):
        self.vault.agent = None
        code, got = self.cli("withdraw", "--all")
        self.assertEqual((code, got["moved"], got["pending"], got["kept"], self.fake.calls), (0, [], [], [], []))
        self.vault.agent = rig.AGENT
        self.fake.fail["/fapi/v3/openOrders"] = rig.NOT_DEPOSITED
        code, got = self.cli("withdraw", "--all")
        self.assertEqual((code, got["moved"], got["pending"], got["kept"]), (0, [], [], []))
        self.assertEqual(self.paths(), [("GET", "/fapi/v3/openOrders")])

    def test_a_key_aster_refuses_or_a_pending_vault_is_not_emptied(self):
        self.fake.fail["/fapi/v3/openOrders"] = aster.ApiError(-1000, "No agent found", 400)
        self.assertEqual(self.cli("withdraw", "--all"), (1, None))
        self.vault.state = "pending"
        aster._CREDS.clear()
        self.assertEqual(self.cli("withdraw", "--all"), (1, None))

    def test_it_runs_only_for_the_wallet_the_butler_pinned(self):
        self.fake.cash("50")
        os.environ["BEVO_SIGNER_ADDRESS"] = "0x" + "22" * 20
        self.assertEqual(self.cli("withdraw", "--all"), (1, None))
        del os.environ["BEVO_SIGNER_ADDRESS"]
        self.assertEqual(self.cli("withdraw", "--all"), (1, None))
        self.assertEqual((self.fake.calls, self.vault.calls, self.butler.calls), ([], [], []))
        self.assertEqual(self.cli("withdraw", "--json")[0], 1)

    def test_a_failure_midway_is_not_the_contract_s_shape(self):
        self.fake.cash("50")
        self.fake.fail["/fapi/v3/account"] = aster.Refused("cannot reach Aster")
        self.assertEqual(self.cli("withdraw", "--all"), (1, None))


if __name__ == "__main__":
    unittest.main()
