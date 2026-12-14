"""`scripts/portfolio.py`: Aster's reads as `portfolio/v1`, with no network.

`FakeAster`, `Vault` and `Butler` stand in for Aster's API, Butler's vault and Butler's own
commands; test_venue.py uses them too.
"""
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
import urllib.parse

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))
import aster  # noqa: E402
import aster_sign as s  # noqa: E402
import portfolio  # noqa: E402

WALLET_KEY = "0x" + "d0" * 32
WALLET = s.address_of(WALLET_KEY).lower()
AGENT_KEY = "0x" + "a7" * 32
AGENT = {"key": AGENT_KEY, "address": s.address_of(AGENT_KEY), "name": "Butler-test",
         "expiresMs": int((time.time() + 200 * 86400) * 1000), "approved": True}
ACCOUNT = {"totalMarginBalance": "152.4", "availableBalance": "101.25", "totalWalletBalance": "150",
           "maxWithdrawAmount": "101.25",
           "assets": [{"asset": "USDT", "walletBalance": "150", "maxWithdrawAmount": "101.25"}]}
POSITION = {"symbol": "BTCUSDT", "positionAmt": "-0.003", "entryPrice": "100000", "markPrice": "99200",
            "unRealizedProfit": "2.4", "liquidationPrice": "131800", "leverage": "5", "marginType": "isolated",
            "isolatedWallet": "59.52", "positionSide": "BOTH", "notional": "-297.6"}
FLAT = {**POSITION, "symbol": "ETHUSDT", "positionAmt": "0", "notional": "0"}
LIMIT_ORDER = {"orderId": 11, "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "origType": "LIMIT",
               "price": "90000", "stopPrice": "0", "origQty": "0.002", "executedQty": "0.0005",
               "reduceOnly": False, "closePosition": False, "time": 1795000000000}
STOP_ORDER = {"orderId": 12, "symbol": "BTCUSDT", "side": "BUY", "type": "STOP_MARKET", "origType": "STOP_MARKET",
              "price": "0", "stopPrice": "110000", "origQty": "0", "executedQty": "0", "reduceOnly": True,
              "closePosition": True, "time": 1795000100000}
TARGET_ORDER = {**STOP_ORDER, "orderId": 13, "type": "TAKE_PROFIT_MARKET", "origType": "TAKE_PROFIT_MARKET",
                "stopPrice": "90500"}
SYMBOLS = [{"symbol": "BTCUSDT", "baseAsset": "BTC", "contractType": "PERPETUAL", "marginAsset": "USDT",
            "status": "TRADING", "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                                             {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"}]},
           {"symbol": "ETHUSDT", "baseAsset": "ETH", "contractType": "PERPETUAL", "marginAsset": "USDT",
            "status": "TRADING", "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                                             {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"}]}]
NOT_DEPOSITED = aster.ApiError(-5050, "This function can only be used after deposit", 400)


def _typed_digest(typed):
    primary = typed["primaryType"]
    fields = [(f["name"], f["type"]) for f in typed["types"][primary]]
    return s.typed_digest(typed["domain"], primary, fields, typed["message"])


class FakeAster:
    """Aster's futures API and chain API, by path. `fail` maps a path to an exception raised in
    place of its answer. Every signed call is checked to be the trading key's."""

    def __init__(self):
        self.calls = []
        self.fail = {}
        self.account = json.loads(json.dumps(ACCOUNT))
        self.positions = []
        self.orders = []
        self.fee = "0.11"
        self.fills = True
        self.withdrawals = []
        self.next_id = 100

    def cash(self, usd):
        self.account.update(maxWithdrawAmount=usd, totalWalletBalance=usd, totalMarginBalance=usd)
        self.account["assets"] = [{"asset": "USDT", "walletBalance": usd, "maxWithdrawAmount": usd}]

    def posts(self, path):
        return [c for c in self.calls if c[0] == "POST" and c[1] == path]

    def _signer(self, body):
        msg, _, sig = body.rpartition("&signature=")
        return s.recover(s.message_digest(msg, aster.REQUEST_CHAIN), urllib.parse.unquote_plus(sig)).lower()

    def __call__(self, method, url, body=None, timeout=20):
        path = urllib.parse.urlsplit(url).path
        q = dict(urllib.parse.parse_qsl(body or "", keep_blank_values=True))
        self.calls.append((method, path, q, timeout))
        if path in self.fail:
            raise self.fail[path]
        if path.startswith("/fapi/") and path not in ("/fapi/v3/exchangeInfo", "/fapi/v3/ticker/bookTicker"):
            if "signature" not in q or self._signer(body) != AGENT["address"].lower() or \
                    q.get("signer") != AGENT["address"]:
                raise AssertionError(f"{path} was not signed by the trading key")
        if method == "GET" and path == "/fapi/v3/account":
            return json.loads(json.dumps(self.account))
        if method == "GET" and path == "/fapi/v3/positionRisk":
            return [p for p in self.positions if q.get("symbol") in (None, p["symbol"])]
        if method == "GET" and path == "/fapi/v3/openOrders":
            return [o for o in self.orders if q.get("symbol") in (None, o["symbol"])]
        if method == "DELETE" and path == "/fapi/v3/order":
            mine = [o for o in self.orders if str(o["orderId"]) == q["orderId"]]
            if not mine:
                raise aster.ApiError(-2011, "Unknown order sent.", 400)
            self.orders.remove(mine[0])
            return {**mine[0], "status": "CANCELED"}
        if method == "GET" and path == "/fapi/v3/exchangeInfo":
            return {"symbols": SYMBOLS}
        if method == "GET" and path == "/fapi/v3/ticker/bookTicker":
            return {"symbol": q["symbol"], "bidPrice": "100000", "askPrice": "100010"}
        if method == "GET" and path == "/fapi/v3/order":
            raise aster.ApiError(-2013, "Order does not exist.", 400)
        if method == "POST" and path == "/fapi/v3/order":
            self.next_id += 1
            held = next(p for p in self.positions if p["symbol"] == q["symbol"])
            filled = q["quantity"] if self.fills else "0"
            if self.fills:
                self.positions.remove(held)
            return {"orderId": self.next_id, "symbol": q["symbol"], "side": q["side"], "type": "LIMIT",
                    "status": "FILLED" if self.fills else "EXPIRED", "origQty": q["quantity"], "executedQty": filled,
                    "price": q["price"], "avgPrice": q["price"] if self.fills else "0", "clientOrderId": q.get(
                        "newClientOrderId")}
        if method == "GET" and path == "/fapi/v3/userTrades":
            return []
        if method == "GET" and path == "/aster-chain/v3/withdraw/estimateFee":
            return {"gasCost": self.fee}
        if method == "POST" and path == "/aster-chain/v3/perp/user-withdraw":
            action = {"type": "Withdraw", "destination": q["receiver"], "destination Chain": "BSC", "token": "USDT",
                      "amount": q["amount"], "fee": q["fee"], "nonce": q["userNonce"], "aster chain": "Mainnet"}
            first = s.recover(s.typed_digest(aster.ACTION_DOMAIN, "Action", aster.ACTION_FIELDS, action),
                              q["userSignature"]).lower()
            if first != WALLET or self._signer(body) != WALLET:
                raise AssertionError("a withdrawal not signed twice by the wallet")
            self.withdrawals.append(q)
            return {"withdrawId": "777", "hash": "0x" + "ab" * 32}
        raise AssertionError(f"unexpected Aster call {method} {path}")


class Vault:
    """vault.mjs read, from memory; a write is a failure: these scripts never write the vault."""

    def __init__(self, agent=None, state="ok"):
        self.agent = agent
        self.state = state
        self.calls = []

    def __call__(self, cmd, owner, *args, send=None):
        self.calls.append((cmd, owner))
        if cmd != "read":
            raise AssertionError("the vault was written")
        return {"ok": True, "agent": dict(self.agent or {}), "state": self.state}


class Butler:
    """`bevo-wallet sign-typed-data` for the wallet: it signs by itself `signs` times, then files a
    card instead."""

    def __init__(self, signs=99):
        self.signs = signs
        self.calls = []

    def __call__(self, argv, timeout=60):
        self.calls.append(argv)
        if argv[:2] != ["bevo-wallet", "sign-typed-data"]:
            raise AssertionError(f"unexpected Butler command {argv[:3]}")
        if self.signs <= 0:
            return {"status": "manual_signing_required", "ok": True}
        self.signs -= 1
        typed = json.loads(argv[argv.index("--data") + 1])
        return {"status": "signed", "ok": True, "signature": s.sign_digest(_typed_digest(typed), WALLET_KEY)}


PATCHED = ("_http", "_vault", "_butler", "_sign_now", "IN_DUTY", "HOME", "SCRATCH_DIR", "MARKETS_FILE",
           "ORDERS_FILE", "LOCK_FILE")


class AsterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        saved = {name: getattr(aster, name) for name in PATCHED}
        self.addCleanup(lambda: [setattr(aster, name, value) for name, value in saved.items()])
        sleep = aster.time.sleep
        self.addCleanup(lambda: setattr(aster.time, "sleep", sleep))
        aster.time.sleep = lambda secs: None
        aster.HOME = aster.SCRATCH_DIR = tmp.name
        for name in ("MARKETS_FILE", "ORDERS_FILE", "LOCK_FILE"):
            setattr(aster, name, os.path.join(tmp.name, os.path.basename(getattr(aster, name))))
        aster._CREDS.clear()
        self.addCleanup(aster._CREDS.clear)
        self.fake = FakeAster()
        self.vault = Vault(AGENT)
        self.butler = Butler()
        aster._http, aster._vault, aster._butler = self.fake, self.vault, self.butler


class ToPortfolioTest(unittest.TestCase):
    def test_the_account_maps_to_portfolio_v1(self):
        out = portfolio.to_portfolio(WALLET, ACCOUNT, [POSITION], [LIMIT_ORDER, STOP_ORDER, TARGET_ORDER],
                                     as_of="2026-11-26T05:00:00Z")
        self.assertEqual(set(out), {"wallet", "asOf", "currency", "valueUsd", "availableUsd", "positions", "orders"})
        self.assertEqual((out["wallet"], out["currency"], out["valueUsd"], out["availableUsd"]),
                         (WALLET, "USD", 152.4, 101.25))
        position = out["positions"][0]
        self.assertEqual({k: position[k] for k in ("id", "market", "outcome", "side", "size", "unit", "entryPrice",
                                                   "markPrice", "valueUsd", "pnlUsd")},
                         {"id": "BTCUSDT", "market": "BTCUSDT", "outcome": None, "side": "short", "size": 0.003,
                          "unit": "BTC", "entryPrice": 100000.0, "markPrice": 99200.0, "valueUsd": 61.92,
                          "pnlUsd": 2.4})
        self.assertEqual(position["details"], [{"label": "Leverage", "value": "5"},
                                               {"label": "Margin mode", "value": "isolated"},
                                               {"label": "Margin (USD)", "value": "59.52"},
                                               {"label": "Size (USD)", "value": "297.6"},
                                               {"label": "Liquidation price", "value": "131800"},
                                               {"label": "Stop loss", "value": "110000"},
                                               {"label": "Take profit", "value": "90500"}])
        limit, stop, target = out["orders"]
        self.assertEqual(limit, {"id": "11", "market": "BTCUSDT", "outcome": None, "side": "buy", "type": "limit",
                                 "price": 90000.0, "size": 0.002, "unit": "BTC", "filled": 0.0005, "reservedUsd": None,
                                 "placedAt": "2026-11-18T11:06:40Z"})
        self.assertEqual((stop["type"], stop["price"], stop["size"], stop["placedAt"]),
                         ("sl", 110000.0, 0.003, "2026-11-18T11:08:20Z"))
        self.assertEqual((target["type"], target["price"]), ("tp", 90500.0))

    def test_a_position_is_worth_its_margin_and_pnl_never_its_size_or_below_zero(self):
        losing = {**POSITION, "unRealizedProfit": "-70"}
        self.assertEqual(portfolio.to_portfolio(WALLET, ACCOUNT, [losing], [])["positions"][0]["valueUsd"], 0)
        account = {**ACCOUNT, "availableBalance": "40", "totalMarginBalance": "101.92"}
        out = portfolio.to_portfolio(WALLET, account, [POSITION], [])
        self.assertAlmostEqual(out["availableUsd"] + out["positions"][0]["valueUsd"], out["valueUsd"])

    def test_a_cross_long_reports_its_share_of_margin_and_no_liquidation_at_zero(self):
        long = {**POSITION, "positionAmt": "0.01", "notional": "992", "marginType": "cross", "leverage": "4",
                "liquidationPrice": "0"}
        position = portfolio.to_portfolio(WALLET, ACCOUNT, [long], [])["positions"][0]
        self.assertEqual((position["side"], position["valueUsd"]), ("long", 250.4))
        self.assertEqual(position["details"], [{"label": "Leverage", "value": "4"},
                                               {"label": "Margin mode", "value": "cross"},
                                               {"label": "Margin (USD)", "value": "248"},
                                               {"label": "Size (USD)", "value": "992"}])

    def test_an_empty_account_is_zero_not_missing(self):
        out = portfolio.to_portfolio(WALLET, {"totalMarginBalance": "0", "availableBalance": "0"}, [], [])
        self.assertEqual((out["valueUsd"], out["availableUsd"], out["positions"], out["orders"]), (0, 0.0, [], []))
        self.assertRegex(out["asOf"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_a_flat_position_and_rows_past_the_cap_are_left_out(self):
        out = portfolio.to_portfolio(WALLET, ACCOUNT, [FLAT] + [POSITION] * 60, [LIMIT_ORDER] * 80)
        self.assertEqual((len(out["positions"]), len(out["orders"])), (50, 50))

    def test_equity_below_zero_is_reported_as_zero(self):
        self.assertEqual(portfolio.to_portfolio(WALLET, {"totalMarginBalance": "-4"}, [], [])["valueUsd"], 0)


class ReadTest(AsterTest):
    def run_main(self, argv=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = portfolio.main(argv if argv is not None else ["--walletid", "w1", "--address", WALLET])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_a_set_up_wallet_is_read_on_its_trading_key_with_short_timeouts(self):
        self.fake.positions = [POSITION, FLAT]
        self.fake.orders = [LIMIT_ORDER, STOP_ORDER]
        real_http = aster._http
        got = self.run_main()
        self.assertEqual((got["ok"], got["status"], got["data"]["valueUsd"], got["data"]["availableUsd"]),
                         (True, "done", 152.4, 101.25))
        self.assertEqual((len(got["data"]["positions"]), len(got["data"]["orders"])), (1, 2))
        self.assertEqual([(m, p) for m, p, _, _ in self.fake.calls],
                         [("GET", "/fapi/v3/account"), ("GET", "/fapi/v3/positionRisk"), ("GET", "/fapi/v3/openOrders")])
        self.assertTrue(all(t <= portfolio.TIMEOUT for *_, t in self.fake.calls))
        self.assertEqual((self.vault.calls, self.butler.calls, aster._http), ([("read", WALLET)], [], real_http))

    def test_a_wallet_with_no_approved_key_here_is_not_used(self):
        for agent in (None, {}, {**AGENT, "approved": False}, {**AGENT, "key": None}):
            self.vault.agent = agent
            aster._CREDS.clear()
            self.assertEqual(self.run_main(), {"ok": True, "status": "not_used"})
        self.assertEqual(self.fake.calls, [])

    def test_an_account_with_no_deposit_yet_is_not_used(self):
        self.fake.fail["/fapi/v3/account"] = NOT_DEPOSITED
        self.assertEqual(self.run_main(), {"ok": True, "status": "not_used"})
        self.fake.fail["/fapi/v3/positionRisk"] = NOT_DEPOSITED
        self.assertEqual(self.run_main(["positions", "--address", WALLET]), {"ok": True, "status": "not_used"})

    def test_a_key_aster_refuses_or_that_ran_out_is_no_credential(self):
        for fail in (aster.ApiError(-2015, "Invalid API-key, IP, or permissions for action", 401),
                     aster.ApiError(-1000, "No agent found", 400)):
            self.fake.fail["/fapi/v3/account"] = fail
            got = self.run_main()
            self.assertEqual((got["ok"], got["status"], got["data"], got["error"]["code"]),
                             (False, "error", None, "NO_CREDENTIAL"))
        self.fake.calls.clear()
        self.vault.agent = {**AGENT, "expiresMs": int(time.time() * 1000) - 1}
        aster._CREDS.clear()
        self.assertEqual(self.run_main()["error"]["code"], "NO_CREDENTIAL")
        self.assertEqual(self.fake.calls, [])

    def test_a_vault_that_cannot_be_read_is_no_credential(self):
        self.vault.state = "pending"
        self.assertEqual(self.run_main()["error"]["code"], "NO_CREDENTIAL")
        aster._vault = lambda *a, **k: (_ for _ in ()).throw(aster.Refused("Butler's vault did not answer"))
        self.assertEqual(self.run_main()["error"]["code"], "NO_CREDENTIAL")
        self.assertEqual(self.fake.calls, [])

    def test_aster_s_refusals_map_to_the_contract_s_codes(self):
        for fail, code in ((aster.ApiError(None, "Too many requests", 429), "RATE_LIMITED"),
                           (aster.ApiError(-1003, "Too many requests", 400), "RATE_LIMITED"),
                           (aster.ApiError(None, "HTTP 503", 503), "VENUE_DOWN"),
                           (aster.ApiError(-1022, "Signature for this request is not valid.", 401), "CREDENTIAL_INVALID"),
                           (aster.ApiError(-1102, "Mandatory parameter was not sent", 400), "UNEXPECTED"),
                           (aster.Refused("cannot reach Aster (timed out); nothing is known"), "VENUE_DOWN")):
            self.fake.fail["/fapi/v3/account"] = fail
            got = self.run_main()
            self.assertEqual((got["ok"], got["status"], got["data"], got["error"]["code"]), (False, "error", None, code))
            self.assertNotIn(AGENT_KEY[2:], json.dumps(got))

    def test_each_subcommand_reads_only_what_it_shows_and_bad_arguments(self):
        self.fake.positions = [POSITION]
        self.fake.orders = [LIMIT_ORDER, STOP_ORDER]
        got = self.run_main(["positions", "--address", WALLET])
        self.assertEqual(list(got["data"]), ["positions"])
        self.assertEqual(got["data"]["positions"][0]["details"][-1], {"label": "Stop loss", "value": "110000"})
        self.assertNotIn("/fapi/v3/account", [p for _, p, _, _ in self.fake.calls])
        self.fake.calls.clear()
        got = self.run_main(["balances", "--address", WALLET])
        self.assertEqual(got["data"], {"valueUsd": 152.4, "availableUsd": 101.25})
        self.assertEqual([p for _, p, _, _ in self.fake.calls], ["/fapi/v3/account"])
        got = self.run_main(["orders", "--address", WALLET])
        self.assertEqual([(o["type"], o["size"]) for o in got["data"]["orders"]], [("limit", 0.002), ("sl", 0.003)])
        for argv in ([], ["--address", "nope"], ["--address", WALLET, "--sign"]):
            self.assertEqual(self.run_main(argv)["error"]["code"], "BAD_ARGS")


if __name__ == "__main__":
    unittest.main()
