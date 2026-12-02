"""`scripts/aster.py` against a fake Aster V3 API, a fake Butler and an in-memory vault. Offline:
any real HTTP request or subprocess fails the test."""
import collections
import contextlib
import copy
import datetime
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time as _time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal as D
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "aster.py"
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "scripts"))
import aster_sign as s  # noqa: E402

OWNER_KEY = "0x" + "a1" * 32
OTHER_KEY = "0x" + "b2" * 32
AGENT_KEY = "0x" + "c3" * 32
OWNER = s.address_of(OWNER_KEY).lower()
OTHER = s.address_of(OTHER_KEY).lower()
AGENT = s.address_of(AGENT_KEY)
ASTER_CLIENT_ID = re.compile(r"^[\.A-Z\:/a-z0-9_-]{1,36}$")
ACTION_DOMAIN = {"name": "Aster", "version": "1", "chainId": 56, "verifyingContract": s.ZERO_ADDRESS}
ACTION_FIELDS = [("type", "string"), ("destination", "address"), ("destination Chain", "string"), ("token", "string"),
                 ("amount", "string"), ("fee", "string"), ("nonce", "uint256"), ("aster chain", "string")]
REGISTER_ORDER = ["user", "nonce", "agentName", "agentAddress", "expired", "signatureChainId", "canSpotTrade",
                  "canPerpTrade", "canWithdraw"]
WITHDRAW_KEYS = ["chainId", "asset", "amount", "fee", "receiver", "userNonce", "signatureType", "userSignature", "nonce",
                 "user", "signature"]


def load(home):
    env = {"ASTER_DEX_HOME": home, "BEVO_SESSION_ID": "", "ASTER_DEX_API": "", "ASTER_DEX_CHAIN_API": "",
           "ASTER_DEX_BSC_RPC": ""}
    saved = list(sys.path)
    with mock.patch.dict(os.environ, env):
        mod = types.ModuleType("aster")
        mod.__file__ = str(SCRIPT)
        exec(compile(SCRIPT.read_text(), str(SCRIPT), "exec"), mod.__dict__)
    sys.path[:] = saved
    return mod


def digest_of(typed):
    """The EIP-712 digest of typed data as a wallet reads it: domain and fields from the JSON itself."""
    assert [f["name"] for f in typed["types"]["EIP712Domain"]] == ["name", "version", "chainId", "verifyingContract"]
    primary = typed["primaryType"]
    fields = [(f["name"], f["type"]) for f in typed["types"][primary]]
    return s.typed_digest(typed["domain"], primary, fields, typed["message"])


def txt(d):
    return format(D(d).normalize(), "f")


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def opt(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


class Clock:
    """The helper's clock: real time (or a fixed `now`) plus every second it slept. Sleeping takes no time."""

    def __init__(self):
        self.now = None
        self.skipped = 0.0

    def time(self):
        return (_time.time() if self.now is None else self.now) + self.skipped

    def sleep(self, seconds):
        self.skipped += seconds

    skip = sleep

    def __getattr__(self, name):
        return getattr(_time, name)


def exchange_symbol(name, base, tick, step, min_qty, market_max, status="TRADING", contract="PERPETUAL", margin="USDT"):
    return {"symbol": name, "pair": name, "contractType": contract, "deliveryDate": 4133404800000, "status": status,
            "baseAsset": base, "quoteAsset": margin, "marginAsset": margin, "pricePrecision": 2, "quantityPrecision": 3,
            "underlyingType": "COIN", "triggerProtect": "0.0500", "liquidationFee": "0.015000", "marketTakeBound": "0.05",
            "filters": [{"filterType": "PRICE_FILTER", "minPrice": tick, "maxPrice": "1000000", "tickSize": tick},
                        {"filterType": "LOT_SIZE", "minQty": min_qty, "maxQty": "1000", "stepSize": step},
                        {"filterType": "MARKET_LOT_SIZE", "minQty": min_qty, "maxQty": market_max, "stepSize": step},
                        {"filterType": "MAX_NUM_ORDERS", "limit": 200},
                        {"filterType": "MAX_NUM_ALGO_ORDERS", "limit": 10},
                        {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        {"filterType": "PERCENT_PRICE", "multiplierUp": "1.0500", "multiplierDown": "0.9500",
                         "multiplierDecimal": "4"}],
            "orderTypes": ["LIMIT", "MARKET", "STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET"],
            "timeInForce": ["GTC", "IOC", "FOK", "GTX"]}


SYMBOLS = [exchange_symbol("BTCUSDT", "BTC", "0.1", "0.001", "0.001", "1"),
           exchange_symbol("ETHUSDT", "ETH", "0.01", "0.001", "0.001", "100"),
           exchange_symbol("DOGEUSDT", "DOGE", "0.00001", "1", "1", "1000000"),
           exchange_symbol("OLDUSDT", "OLD", "0.0001", "1", "1", "100000", status="SETTLING"),
           exchange_symbol("BTCUSDT_261225", "BTC", "0.1", "0.001", "0.001", "1", contract="CURRENT_QUARTER"),
           exchange_symbol("ETHUSDC", "ETH", "0.01", "0.001", "0.001", "100", margin="USDC")]
BTC_BRACKETS = [{"bracket": 1, "initialLeverage": 50, "notionalCap": 50000, "notionalFloor": 0, "maintMarginRatio": 0.004,
                 "cum": 0.0},
                {"bracket": 2, "initialLeverage": 25, "notionalCap": 250000, "notionalFloor": 50000,
                 "maintMarginRatio": 0.005, "cum": 50.0},
                {"bracket": 3, "initialLeverage": 10, "notionalCap": 1000000, "notionalFloor": 250000,
                 "maintMarginRatio": 0.01, "cum": 1300.0}]
OTHER_BRACKETS = [{"bracket": 1, "initialLeverage": 20, "notionalCap": 1000000, "notionalFloor": 0,
                   "maintMarginRatio": 0.01, "cum": 0.0}]
TICKERS = {"BTCUSDT": ("99950.0", "1.200", "5000000000.00"), "ETHUSDT": ("3000.00", "-0.500", "2000000000.00"),
           "DOGEUSDT": ("0.20000", "3.000", "100000000.00"), "OLDUSDT": ("1.0000", "0", "9000000000.00")}
PUBLIC = ("/fapi/v3/exchangeInfo", "/fapi/v3/depth", "/fapi/v3/premiumIndex", "/fapi/v3/ticker/24hr",
          "/fapi/v3/ticker/bookTicker", "/aster-chain/v3/withdraw/estimateFee")
SIGNED_BY_WALLET = ("/fapi/v3/registerAndApproveAgent", "/aster-chain/v3/perp/user-withdraw")

Call = collections.namedtuple("Call", "method path params keys body")


class FakeAster:
    """Aster's V3 futures API and chain API in memory. Every request signed by a trading key is checked:
    query, then nonce, user and signer, the signature last and recoverable to an agent Aster lists."""

    def __init__(self, mod, clock):
        self.mod, self.clock = mod, clock
        self.lock = threading.Lock()  # the helper reads several endpoints side by side
        self.calls = []
        self.nonces = []
        self.errors = []    # (method, path, exception, params it must match): raised once, by the first match
        self.agents = {}    # wallet (lowercase) -> {agent address (lowercase): Aster's agent row}
        self.deposited = True
        self.account = {"totalWalletBalance": "1000.00", "totalMarginBalance": "1000.00", "totalUnrealizedProfit": "0.00",
                        "availableBalance": "1000.00", "maxWithdrawAmount": "1000.00"}
        self.marks = {"BTCUSDT": "99950.0", "ETHUSDT": "3000.00", "DOGEUSDT": "0.20000", "OLDUSDT": "1.0000"}
        self.books = {"BTCUSDT": {"asks": [["100000.0", "0.010"], ["100100.0", "0.020"], ["100500.0", "5"]],
                                  "bids": [["99900.0", "0.010"], ["99800.0", "0.020"], ["99000.0", "5"]]},
                      "ETHUSDT": {"asks": [["3000.10", "10"]], "bids": [["2999.90", "10"]]},
                      "DOGEUSDT": {"asks": [["0.20000", "100000"]], "bids": [["0.19990", "100000"]]},
                      "OLDUSDT": {"asks": [["1.0000", "1000"]], "bids": [["0.9990", "1000"]]}}
        self.funding = "0.00010000"
        self.pos = {}       # symbol -> {"amt", "entry", "extra": positionRisk fields to override}
        self.leverage = {}
        self.margin_type = {}
        self.multi_assets = True
        self.margin_refusal = None
        self.fill_nothing = False
        self.answer_new = False  # an IOC order's POST answers NEW before it settles, as Aster sometimes does
        self.orders = []
        self.trades = []
        self.fee = 0.5
        self.withdrawals = []
        self.next_id = 1001

    def fail(self, method, path, code, msg, **where):
        self.errors.append((method, path, self.mod.ApiError(code, msg, 400), where))

    def __call__(self, method, url, body=None, timeout=20):
        mod = self.mod
        base = mod.CHAIN_API if url.startswith(mod.CHAIN_API) else mod.API
        assert url.startswith(base), url
        path = url[len(base):]
        pairs = urllib.parse.parse_qsl(body or "", keep_blank_values=True)
        q = dict(pairs)
        self.calls.append(Call(method, path, q, [k for k, _ in pairs], body or ""))
        if path not in PUBLIC and path not in SIGNED_BY_WALLET:
            self._check_agent(q, [k for k, _ in pairs], body)
        with self.lock:
            hit = next((e for e in self.errors if e[:2] == (method, path)
                        and all(q.get(k) == v for k, v in e[3].items())), None)
            if hit:
                self.errors.remove(hit)
        if hit:
            raise hit[2]
        if (not self.deposited and path.startswith("/fapi/v3/") and path not in PUBLIC
                and path not in ("/fapi/v3/agent", "/fapi/v3/registerAndApproveAgent")):
            raise mod.ApiError(-5050, "The account does not exist.", 400)
        return self._answer(method, path, q, body or "")

    def _check_agent(self, q, keys, body):
        assert keys[-4:] == ["nonce", "user", "signer", "signature"], keys
        msg = body[:body.rindex("&signature=")]
        signer = s.recover(s.message_digest(msg, 1666), q["signature"])
        assert signer == q["signer"] and q["user"] == s.checksum(q["user"]), (signer, q)
        self.nonces.append(int(q["nonce"]))
        if signer.lower() not in self.agents.get(q["user"].lower(), {}):
            raise self.mod.ApiError(-1000, "No agent found", 400)

    def _err(self, code, msg):
        return self.mod.ApiError(code, msg, 400)

    def _answer(self, method, path, q, body):
        sym = q.get("symbol")
        if sym and sym not in self.marks and path != "/fapi/v3/exchangeInfo":
            raise self._err(-1121, "Invalid symbol.")
        now_ms = int(self.clock.time() * 1000)
        if path == "/fapi/v3/exchangeInfo":
            return {"timezone": "UTC", "serverTime": now_ms, "symbols": copy.deepcopy(SYMBOLS)}
        if path == "/fapi/v3/depth":
            return {"lastUpdateId": 1, "E": now_ms, "T": now_ms, **copy.deepcopy(self.books[sym])}
        if path == "/fapi/v3/premiumIndex":
            return {"symbol": sym, "markPrice": self.marks[sym], "indexPrice": self.marks[sym],
                    "estimatedSettlePrice": self.marks[sym], "lastFundingRate": self.funding,
                    "interestRate": "0.00010000", "nextFundingTime": 1764662400000, "time": now_ms}
        if path == "/fapi/v3/ticker/24hr":
            rows = [{"symbol": k, "lastPrice": v[0], "priceChangePercent": v[1], "quoteVolume": v[2], "count": 1}
                    for k, v in TICKERS.items()]
            return next(r for r in rows if r["symbol"] == sym) if sym else rows
        if path == "/fapi/v3/ticker/bookTicker":
            book = self.books[sym]
            return {"symbol": sym, "bidPrice": book["bids"][0][0], "bidQty": book["bids"][0][1],
                    "askPrice": book["asks"][0][0], "askQty": book["asks"][0][1], "time": now_ms}
        if path == "/fapi/v3/account":
            return {**self.account, "feeTier": 0, "canTrade": True, "positions": [],
                    "assets": [{"asset": "USDT", "walletBalance": self.account["totalWalletBalance"],
                                "availableBalance": self.account["availableBalance"],
                                "maxWithdrawAmount": self.account["maxWithdrawAmount"]}]}
        if path == "/fapi/v3/positionRisk":
            names = [sym] if sym else sorted(set(self.pos) | set(self.leverage))
            return [self._risk_row(n) for n in names]
        if path == "/fapi/v3/openOrders":
            return [dict(o) for o in self.orders if o["status"] == "NEW" and (not sym or o["symbol"] == sym)]
        if path == "/fapi/v3/order" and method == "POST":
            return self._place(q)
        if path == "/fapi/v3/order" and method == "GET":
            found = self._find(q)
            if not found:
                raise self._err(-2013, "Order does not exist.")
            return dict(found)
        if path == "/fapi/v3/order" and method == "DELETE":
            found = self._find(q)
            if not found or found["status"] != "NEW":
                raise self._err(-2011, "Unknown order sent.")
            found["status"] = "CANCELED"
            return dict(found)
        if path == "/fapi/v3/userTrades":
            rows = [t for t in self.trades if t["symbol"] == sym and t["time"] >= int(q.get("startTime") or 0)]
            return copy.deepcopy(rows[-int(q.get("limit") or 500):])
        if path == "/fapi/v3/commissionRate":
            return {"symbol": sym, "makerCommissionRate": "0.0002", "takerCommissionRate": "0.0004"}
        if path == "/fapi/v3/leverageBracket":
            return [{"symbol": sym, "notionalCoef": 1.0,
                     "brackets": copy.deepcopy(BTC_BRACKETS if sym == "BTCUSDT" else OTHER_BRACKETS)}]
        if path == "/fapi/v3/multiAssetsMargin" and method == "GET":
            return {"multiAssetsMargin": self.multi_assets}
        if path == "/fapi/v3/multiAssetsMargin":
            self.multi_assets = q["multiAssetsMargin"] == "true"
            return {"code": 200, "msg": "success"}
        if path == "/fapi/v3/marginType":
            want = q["marginType"].lower()
            if self.multi_assets and want == "isolated":
                raise self._err(-4168, "Unable to adjust to isolated-margin mode under the Multi-Assets mode.")
            if self.margin_refusal:
                raise self._err(self.margin_refusal, "Margin type cannot be changed if there exists open orders.")
            if self.margin_type.get(sym, "cross") == want:
                raise self._err(-4046, "No need to change margin type.")
            self.margin_type[sym] = want
            return {"code": 200, "msg": "success"}
        if path == "/fapi/v3/leverage":
            self.leverage[sym] = int(q["leverage"])
            return {"leverage": int(q["leverage"]), "maxNotionalValue": "1000000", "symbol": sym}
        if path == "/fapi/v3/agent":
            return list(copy.deepcopy(self.agents.get(q["user"].lower(), {})).values())
        if path == "/fapi/v3/registerAndApproveAgent":
            msg = "&".join(f"{k}={q[k]}" for k in REGISTER_ORDER)
            signer = s.recover(s.message_digest(msg, int(q["signatureChainId"])), q["signature"])
            assert signer.lower() == q["user"].lower(), "a key approval not signed by its wallet was posted"
            self.agents.setdefault(q["user"].lower(), {})[q["agentAddress"].lower()] = {
                "agentName": q["agentName"], "agentAddress": q["agentAddress"], "ipWhitelist": "",
                "expired": int(q["expired"]), "canSpotTrade": False, "canPerpTrade": True, "canWithdraw": False}
            return {"code": 200, "msg": "success"}
        if path == "/aster-chain/v3/withdraw/estimateFee":
            return {"gasPrice": 0.1, "gasLimit": 21000, "nativePrice": 600, "tokenPrice": 1, "gasCost": self.fee}
        if path == "/aster-chain/v3/perp/user-withdraw":
            msg = body[:body.rindex("&signature=")]
            assert s.recover(s.message_digest(msg, 1666), q["signature"]).lower() == q["user"].lower()
            action = {"type": "Withdraw", "destination": q["receiver"], "destination Chain": "BSC", "token": "USDT",
                      "amount": q["amount"], "fee": q["fee"], "nonce": q["userNonce"], "aster chain": "Mainnet"}
            digest = s.typed_digest(ACTION_DOMAIN, "Action", ACTION_FIELDS, action)
            assert s.recover(digest, q["userSignature"]).lower() == q["user"].lower()
            self.withdrawals.append(q)
            return {"withdrawId": "7001", "hash": "0x" + "ab" * 32}
        raise AssertionError(f"unexpected request {method} {path}")

    def _amt(self, sym):
        return (self.pos.get(sym) or {}).get("amt", D(0))

    def _risk_row(self, sym):
        held = self.pos.get(sym) or {"amt": D(0), "entry": D(0), "extra": {}}
        lev, mt = self.leverage.get(sym, 20), self.margin_type.get(sym, "cross")
        mark, amt, entry = D(self.marks[sym]), held["amt"], held["entry"]
        wallet = abs(amt) * entry / lev if mt == "isolated" else D(0)
        row = {"symbol": sym, "positionAmt": txt(amt), "entryPrice": txt(entry), "markPrice": txt(mark),
               "unRealizedProfit": txt((mark - entry) * amt), "liquidationPrice": "0", "leverage": str(lev),
               "maxNotionalValue": "250000", "marginType": mt, "isolatedMargin": txt(wallet), "isAutoAddMargin": "false",
               "positionSide": "BOTH", "notional": txt(amt * mark), "isolatedWallet": txt(wallet), "updateTime": 0}
        row.update(held.get("extra") or {})
        return row

    def hold(self, sym, amt, entry, lev=10, margin="isolated", **extra):
        self.pos[sym] = {"amt": D(amt), "entry": D(entry), "extra": extra}
        self.leverage[sym], self.margin_type[sym] = lev, margin

    def rest(self, sym, side, kind, price="0", qty="0", stop="0", close=False, status="NEW", cid=None, **extra):
        o = {"orderId": self.next_id, "symbol": sym, "status": status, "clientOrderId": cid or f"web_{self.next_id}",
             "price": price, "avgPrice": "0", "origQty": qty, "executedQty": "0", "cumQuote": "0", "timeInForce": "GTC",
             "type": kind, "origType": kind, "reduceOnly": close, "closePosition": close, "side": side,
             "positionSide": "BOTH", "stopPrice": stop, "workingType": "MARK_PRICE", "priceProtect": True,
             "updateTime": 0, **extra}
        self.next_id += 1
        self.orders.append(o)
        return str(o["orderId"])

    def _find(self, q):
        for o in self.orders:
            if o["symbol"] == q.get("symbol") and (str(o["orderId"]) == q.get("orderId")
                                                    or o["clientOrderId"] == q.get("origClientOrderId")):
                return o
        return None

    def _place(self, q):
        cid = q.get("newClientOrderId") or ""
        if not ASTER_CLIENT_ID.match(cid):
            raise self._err(-1100, "Illegal characters found in parameter 'newClientOrderId'; legal range is "
                                   "'^[\\.A-Z\\:/a-z0-9_-]{1,36}$'.")
        if any(o["clientOrderId"] == cid for o in self.orders):
            raise self._err(-4116, "ClientOrderId is duplicated.")
        sym, side, kind = q["symbol"], q["side"], q["type"]
        o = {"orderId": self.next_id, "symbol": sym, "status": "NEW", "clientOrderId": cid, "price": q.get("price", "0"),
             "avgPrice": "0", "origQty": q.get("quantity", "0"), "executedQty": "0", "cumQuote": "0",
             "timeInForce": q.get("timeInForce", "GTC"), "type": kind, "origType": kind,
             "reduceOnly": q.get("reduceOnly") == "true", "closePosition": q.get("closePosition") == "true",
             "side": side, "positionSide": "BOTH", "stopPrice": q.get("stopPrice", "0"),
             "workingType": q.get("workingType", "CONTRACT_PRICE"), "priceProtect": q.get("priceProtect") == "TRUE",
             "updateTime": int(self.clock.time() * 1000)}
        self.next_id += 1
        if kind == "LIMIT" and o["timeInForce"] == "IOC":
            want = D(q["quantity"])
            if o["reduceOnly"]:
                want = min(want, abs(self._amt(sym)))
            filled, cost = self._match(sym, side, want, D(q["price"]))
            if filled:
                self._fill(o, filled, cost)
            o["status"] = "FILLED" if filled == D(q["quantity"]) else "EXPIRED"
        self.orders.append(o)
        if self.answer_new and o["timeInForce"] == "IOC":
            return {**o, "status": "NEW", "executedQty": "0", "avgPrice": "0"}
        return dict(o)

    def _match(self, sym, side, want, limit):
        filled = cost = D(0)
        if self.fill_nothing:
            return filled, cost
        for price, size in self.books[sym]["asks" if side == "BUY" else "bids"]:
            price, size = D(price), D(size)
            if filled >= want or (side == "BUY" and price > limit) or (side == "SELL" and price < limit):
                break
            take = min(size, want - filled)
            filled, cost = filled + take, cost + take * price
        return filled, cost

    def _fill(self, o, qty, cost):
        price, sym = cost / qty, o["symbol"]
        o.update(executedQty=txt(qty), cumQuote=txt(cost), avgPrice=txt(price))
        signed_qty = qty if o["side"] == "BUY" else -qty
        held = self.pos.setdefault(sym, {"amt": D(0), "entry": D(0), "extra": {}})
        realized = D(0)
        if held["amt"] and (held["amt"] > 0) != (signed_qty > 0):
            realized = (price - held["entry"]) * qty * (1 if held["amt"] > 0 else -1)
        else:
            held["entry"] = (held["entry"] * abs(held["amt"]) + cost) / (abs(held["amt"]) + qty)
        held["amt"] += signed_qty
        if held["amt"] == 0:
            del self.pos[sym]
        self.trades.append({"symbol": sym, "id": len(self.trades) + 1, "orderId": o["orderId"], "side": o["side"],
                            "price": txt(price), "qty": txt(qty), "realizedPnl": txt(realized), "marginAsset": "USDT",
                            "quoteQty": txt(cost), "commission": txt(cost * D("0.0004")), "commissionAsset": "USDT",
                            "time": int(self.clock.time() * 1000), "positionSide": "BOTH", "buyer": o["side"] == "BUY",
                            "maker": False})


class FakeButler:
    """The Butler commands the helper runs. `auto`: a duty whose wallet signs and sends by itself. A card
    filed for the owner is approved when polled if `card_signer` is a key, declined if it is "rejected",
    and left waiting if it is None."""

    def __init__(self, key, log, clock):
        self.key, self.log, self.clock = key, log, clock
        self.auto = False
        self.scope = "duty"
        self.locale = None
        self.card_signer = None
        self.cards = {}
        self.ledger = {}           # idempotency key -> Butler's ledger row for a send or a trade
        self.calls, self.sends, self.trades = [], [], []
        self.send_answer = self.trade_answer = self.sign_answer = None
        self.wallets = []

    def __call__(self, argv, timeout=60):
        self.calls.append(argv)
        self.log.append(("butler", " ".join(argv[:2])))
        head = argv[:2]
        if head == ["bevo-wallet", "signer"]:
            return {"signerWallet": s.address_of(self.key), "walletScope": self.scope}
        if head == ["bevo-read", "me"]:
            return {"user": {"locale": self.locale}}
        if head == ["bevo-wallet", "sign-typed-data"]:
            typed = json.loads(opt(argv, "--data"))
            assert str(typed["domain"]["chainId"]) == opt(argv, "--chain-id")
            assert isinstance(json.loads(opt(argv, "--reading")), dict)
            key = opt(argv, "--idempotency-key")
            if self.sign_answer:
                return self.sign_answer(argv)
            if self.auto and "--auto-execute" in argv:
                return {"status": "signed", "signature": s.sign_digest(digest_of(typed), self.key)}
            self.cards[key] = {"typed": typed, "status": "pending", "argv": argv}
            return {"status": "manual_signing_required", "ok": True, "idempotencyKey": key}
        if head == ["bevo-read", "request"]:
            key, card = argv[2], self.cards.get(argv[2])
            if card is None:
                return dict(self.ledger.get(key) or {"status": "not_found"})
            if card["status"] == "pending" and self.card_signer == "rejected":
                card["status"] = "rejected"
            elif card["status"] == "pending" and self.card_signer:
                card.update(status="confirmed", signature=s.sign_digest(digest_of(card["typed"]), self.card_signer))
            row = {"key": key, "route": opt(argv, "--route"), "state": "manual", "approvalStatus": card["status"]}
            if card["status"] == "confirmed":
                row["approvalOutcome"] = {"signature": card["signature"]}
            return row
        if head == ["bevo-wallet", "send-transaction"]:
            self.sends.append(argv)
            return self._money(argv, self.send_answer)
        if head == ["acp", "trade"]:
            self.trades.append(argv)
            return self._money(argv, self.trade_answer)
        if head == ["bevo-wallet", "list"]:
            return {"wallets": copy.deepcopy(self.wallets), "count": len(self.wallets)}
        raise AssertionError(f"unexpected Butler command {argv[:3]}")

    def _money(self, argv, answer):
        if answer:
            return answer(argv)
        key = opt(argv, "--idempotency-key")
        if key in self.ledger:
            return {"status": "replayed", "code": "IDEMPOTENT_IN_FLIGHT"}
        if self.auto and ("--auto-execute" in argv or argv[0] == "acp"):
            self.ledger[key] = {"state": "executed", "updatedAt": iso(self.clock.time())}
            return {"status": "executed", "executed": True, "txHash": "0x" + "cd" * 32}
        self.ledger[key] = {"state": "manual", "approvalStatus": "pending"}
        return {"status": "manual_signing_required", "approvalId": len(self.ledger)}


class Vault:
    """vault.mjs's read and set, answered from memory: one venue credential per wallet."""

    def __init__(self, log):
        self.items, self.sets, self.log = {}, [], log
        self.restoring = False  # the vault waits to be restored from the owner's phone

    def __call__(self, cmd, owner, *args, send=None):
        agent = self.items.setdefault(owner, {})
        if cmd == "read" and self.restoring:
            return {"ok": True, "state": "pending"}
        if cmd == "read":
            return {"ok": True, "agent": copy.deepcopy(agent)}
        if cmd == "set":
            fields = json.loads(send)
            self.sets.append((owner, args, fields))
            self.log.append(("vault", "set"))
            for name, value in fields.items():
                if value is None:
                    agent.pop(name, None)
                else:
                    agent[name] = value
            return {"ok": True}
        raise AssertionError(f"unknown vault command {cmd}")


class AsterTest(unittest.TestCase):
    APPROVED = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        for target in ("urllib.request.urlopen", "subprocess.run", "subprocess.Popen"):
            patcher = mock.patch(target, side_effect=AssertionError(f"{target} reached in an offline test"))
            patcher.start()
            self.addCleanup(patcher.stop)
        a = self.a = load(self.home)
        a.HOME = self.home
        for name, file in (("MARKETS_FILE", "markets.json"), ("BRACKETS_FILE", "brackets.json"),
                           ("ORDERS_FILE", "orders.json"), ("LOCK_FILE", ".lock"), ("READY_FILE", "ready.json"),
                           ("SIGNER_FILE", "signer.json")):
            setattr(a, name, os.path.join(self.home, file))
        a.SCRATCH_DIR = self.home
        self.clock = Clock()
        a.time = self.clock
        # The default argument binds CARD_WAIT_S when the function is defined, so it is rebound too.
        a.CARD_WAIT_S = 9
        a._sign_now.__defaults__ = (a.CARD_WAIT_S,)
        self.real = {n: getattr(a, n) for n in ("_http", "_butler", "_vault", "_usdt_on_bsc", "refresh_platforms")}
        self.log = []
        self.fake = FakeAster(a, self.clock)
        a._http = self.fake
        self.butler = FakeButler(OWNER_KEY, self.log, self.clock)
        a._butler = self.butler
        self.vault = Vault(self.log)
        a._vault = self.vault
        self.platforms = []
        a.refresh_platforms = self.platforms.append
        self.bsc = D("0")
        a._usdt_on_bsc = lambda wallet: self.bsc
        if self.APPROVED:
            self.approved()

    def approved(self, days=300, listed=True):
        self.vault.items[OWNER] = {"key": AGENT_KEY, "address": AGENT, "name": "Butler-" + AGENT[2:10].lower(),
                                   "expiresMs": int((self.clock.time() + days * 86400) * 1000), "approved": True}
        if listed:
            self.fake.agents[OWNER] = {AGENT.lower(): {"agentName": "Butler", "agentAddress": AGENT}}
        self.a._CREDS.clear()

    def refused(self, fn, *args, **kw):
        with self.assertRaises(self.a.Refused) as e:
            fn(*args, **kw)
        return str(e.exception)

    def calls(self, method, path):
        return [c for c in self.fake.calls if c.method == method and c.path == path]

    def posts(self, path):
        return [c.params for c in self.calls("POST", path)]

    def mine(self, params):
        """A request's own parameters, without the signing tail."""
        return {k: v for k, v in params.items() if k not in ("nonce", "user", "signer", "signature")}

    def typed(self, prepared):
        return json.loads(pathlib.Path(prepared["typedDataFile"]).read_text())

    def reading(self, prepared):
        return json.loads(pathlib.Path(prepared["readingFile"]).read_text())

    def sign(self, prepared, key=OWNER_KEY):
        return s.sign_digest(self.a.approval_digest(self.typed(prepared)["message"]), key)

    def confirm(self, prepared, key=OWNER_KEY):
        return self.a.confirm(OWNER, prepared["key"], self.sign(prepared, key))

    def pending_path(self, key):
        return pathlib.Path(self.a._pending_file(key))

    def pending(self, key):
        return json.loads(self.pending_path(key).read_text())

    def write_pending(self, key, message):
        self.pending_path(key).write_text(json.dumps(message))

    def prepare_open(self, key="k1", **kw):
        args = dict(symbol="BTC", direction="long", size="0.02", leverage=10, worst_price="100500", key=key)
        args.update(kw)
        return self.a.open_position(OWNER, **args)


class SignedRequestTest(AsterTest):
    def test_the_query_ends_nonce_user_signer_and_the_agent_keys_signature_goes_last(self):
        self.a.signed(OWNER, "GET", "/fapi/v3/positionRisk", [("symbol", "BTCUSDT"), ("skipped", None)])
        call = self.fake.calls[-1]
        self.assertEqual(call.keys, ["symbol", "nonce", "user", "signer", "signature"])
        self.assertEqual((call.params["user"], call.params["signer"]), (s.checksum(OWNER), AGENT))
        msg = call.body.rsplit("&signature=", 1)[0]
        self.assertEqual(msg, f"symbol=BTCUSDT&nonce={call.params['nonce']}&user={s.checksum(OWNER)}&signer={AGENT}")
        self.assertEqual(s.recover(s.message_digest(msg, 1666), call.params["signature"]), AGENT)

    def test_nonces_are_microseconds_and_strictly_increase_on_a_still_clock(self):
        self.clock.now = 1_764_600_000.0
        for _ in range(3):
            self.a.signed(OWNER, "GET", "/fapi/v3/account")
        self.assertEqual(self.fake.nonces, [1764600000000000, 1764600000000001, 1764600000000002])

    def test_a_timed_out_nonce_is_sent_once_more_with_a_fresh_one(self):
        self.fake.fail("GET", "/fapi/v3/account", -1000, "Request timed out, check your device time")
        self.assertEqual(self.a.signed(OWNER, "GET", "/fapi/v3/account")["availableBalance"], "1000.00")
        self.assertEqual(len(self.fake.nonces), 2)
        self.assertLess(self.fake.nonces[0], self.fake.nonces[1])

    def test_a_second_time_out_is_refused_and_not_retried_again(self):
        for _ in range(3):
            self.fake.fail("GET", "/fapi/v3/account", -1000, "Request timed out")
        self.assertIn("Aster refused it: -1000 - Request timed out", self.refused(self.a.signed, OWNER, "GET",
                                                                                  "/fapi/v3/account"))
        self.assertEqual(len(self.calls("GET", "/fapi/v3/account")), 2)

    def test_no_account_yet_is_not_deposited(self):
        self.fake.deposited = False
        self.assertEqual(self.refused(self.a.signed, OWNER, "GET", "/fapi/v3/account"), self.a.NOT_DEPOSITED)

    def test_a_key_aster_no_longer_takes_is_key_refused(self):
        self.fake.fail("GET", "/fapi/v3/account", -2015, "Invalid API-key, IP, or permissions for action.")
        self.assertEqual(self.refused(self.a.signed, OWNER, "GET", "/fapi/v3/account"), self.a.KEY_REFUSED)
        self.fake.fail("GET", "/fapi/v3/account", -1000, "Signature check failed")
        self.assertEqual(self.refused(self.a.signed, OWNER, "GET", "/fapi/v3/account"), self.a.KEY_REFUSED)
        self.fake.agents.clear()
        self.assertEqual(self.refused(self.a.signed, OWNER, "GET", "/fapi/v3/account"), self.a.KEY_REFUSED)

    def test_any_other_refusal_is_aster_s_own_words(self):
        self.fake.fail("GET", "/fapi/v3/account", -1121, "Invalid symbol.")
        with self.assertRaises(self.a.ApiError) as e:
            self.a.signed(OWNER, "GET", "/fapi/v3/account")
        self.assertEqual((e.exception.code, str(e.exception)), (-1121, "Aster refused it: -1121 - Invalid symbol."))

    def test_a_vault_still_being_restored_reads_no_key(self):
        self.vault.restoring = True
        self.a._CREDS.clear()
        self.assertEqual(self.refused(self.a.signed, OWNER, "GET", "/fapi/v3/account"), self.a.VAULT_PENDING)
        self.assertEqual(self.fake.calls, [])

    def test_without_an_approved_key_or_after_it_expires_nothing_is_sent(self):
        self.vault.items.clear()
        self.a._CREDS.clear()
        self.assertEqual(self.refused(self.a.signed, OWNER, "GET", "/fapi/v3/account"), self.a.NEEDS_SETUP)
        self.approved(days=-1)
        self.assertEqual(self.refused(self.a.signed, OWNER, "GET", "/fapi/v3/account"), self.a.KEY_REFUSED)
        self.assertEqual(self.fake.calls, [])

    def test_an_unreachable_aster_is_read_again_once_but_never_posted_again(self):
        self.fake.errors.append(("GET", "/fapi/v3/account", self.a.Refused("cannot reach Aster (timed out)"), {}))
        self.a.signed(OWNER, "GET", "/fapi/v3/account")
        self.assertEqual(len(self.calls("GET", "/fapi/v3/account")), 2)
        self.fake.errors.append(("POST", "/fapi/v3/leverage", self.a.Refused("cannot reach Aster (timed out)"), {}))
        self.assertIn("cannot reach", self.refused(self.a.signed, OWNER, "POST", "/fapi/v3/leverage",
                                                   [("symbol", "BTCUSDT"), ("leverage", 5)]))
        self.assertEqual(len(self.posts("/fapi/v3/leverage")), 1)


class MarketsTest(AsterTest):
    def test_a_coin_or_a_symbol_in_any_common_spelling_is_its_usdt_perpetual(self):
        for spelled in ("btc", "BTC", "BTCUSDT", "btc-usdt", "BTC/USDT", "btcusdt.p", "BTCUSDTPERP"):
            self.assertEqual(self.a._pair(spelled)["market"], "BTCUSDT", spelled)
        self.assertEqual(self.a._pair("DOGEUSDT.P")["market"], "DOGEUSDT")

    def test_a_coin_with_perp_after_it_is_its_usdt_perpetual(self):
        for spelled in ("BTCPERP", "btc-perp"):
            self.assertEqual(self.a._pair(spelled)["market"], "BTCUSDT", spelled)

    def test_a_market_aster_does_not_list_is_refused_with_its_close_matches(self):
        self.assertEqual(self.refused(self.a._pair, "BTCC"),
                         "Aster lists no USDT perpetual for BTCC; close matches: BTCUSDT, ETHUSDT. Nothing was done")
        self.assertEqual(self.refused(self.a._pair, "zzzzzzzzzz"),
                         "Aster lists no USDT perpetual for zzzzzzzzzz. Nothing was done")

    def test_only_usdt_margined_perpetuals_are_listed_with_their_filters(self):
        rows = self.a._symbols()
        self.assertEqual([r["market"] for r in rows], ["BTCUSDT", "ETHUSDT", "DOGEUSDT", "OLDUSDT"])
        self.assertEqual(rows[0], {"market": "BTCUSDT", "base": "BTC", "status": "TRADING", "tick": "0.1",
                                   "step": "0.001", "minQty": "0.001", "maxQty": "1000", "marketMaxQty": "1",
                                   "minNotional": "5", "up": "1.0500", "down": "0.9500"})
        self.assertIn("lists no USDT perpetual", self.refused(self.a._pair, "BTCUSDT_261225"))
        self.assertIn("lists no USDT perpetual", self.refused(self.a._pair, "ETHUSDC"))

    def test_the_list_is_read_once_in_ten_minutes(self):
        self.a._pair("btc")
        self.a._pair("eth")
        self.assertEqual(len(self.calls("GET", "/fapi/v3/exchangeInfo")), 1)
        self.clock.skip(601)
        self.a._pair("btc")
        self.assertEqual(len(self.calls("GET", "/fapi/v3/exchangeInfo")), 2)

    def test_markets_lists_the_busiest_open_ones_and_a_search_finds_any(self):
        got = self.a.markets()
        self.assertEqual(got["count"], 3)
        self.assertEqual(got["busiest"], ["BTC 99950.0 (1.200% 24h, $5,000,000,000.00 traded)",
                                          "ETH 3000.00 (-0.500% 24h, $2,000,000,000.00 traded)",
                                          "DOGE 0.20000 (3.000% 24h, $100,000,000.00 traded)"])
        found = self.a.markets("old")
        self.assertEqual(found["count"], 1)
        self.assertEqual(found["markets"][0], {"market": "OLDUSDT", "base": "OLD", "price": "1.0000", "change24hPct": "0",
                                               "volume24hUsd": 9000000000.0, "open": False, "status": "SETTLING"})

    def test_one_market_gives_prices_funding_steps_and_its_leverage_cap(self):
        got = self.a.market("btc", OWNER)
        self.assertEqual((got["market"], got["bid"], got["ask"], got["markPrice"], got["maxLeverage"]),
                         ("BTCUSDT", "99900.0", "100000.0", "99950.0", 50))
        self.assertEqual(got["funding"], {"ratePct": "0.01", "who": "longs pay shorts", "next": "2025-12-02 08:00 UTC"})
        self.assertEqual((got["sizeStep"], got["minSize"], got["priceStep"], got["minOrderUsd"]),
                         ("0.001", "0.001", "0.1", "5"))
        self.assertNotIn("notOpenBecause", got)
        self.assertEqual(self.a.market("old")["notOpenBecause"], "Aster has this market SETTLING")
        self.fake.funding = "-0.0002"
        self.assertEqual(self.a.market("btc")["funding"]["who"], "shorts pay longs")

    def test_an_unfunded_account_gets_no_leverage_cap_and_says_why(self):
        self.fake.deposited = False
        got = self.a.market("btc", OWNER)
        self.assertIsNone(got["maxLeverage"])
        self.assertIn("only to a funded account", got["maxLeverageNote"])


class QuoteTest(AsterTest):
    def q(self, **kw):
        args = dict(symbol="BTC", direction="long", usd=None, margin=None, size=None, leverage=10, limit=None,
                    stop_loss=None, take_profit=None, slippage=None)
        args.update(kw)
        return self.a.quote(OWNER, **args)

    def test_exactly_one_of_margin_usd_or_size(self):
        for kw in ({}, {"usd": "100", "size": "0.01"}, {"margin": "10", "usd": "100"}):
            self.assertIn("give exactly one of --margin", self.refused(self.q, **kw))

    def test_size_is_rounded_down_to_the_step_and_margin_or_usd_become_a_size(self):
        self.assertEqual(self.q(size="0.0219")["size"], "0.021")
        got = self.q(margin="100")
        self.assertEqual((got["size"], got["position_usd"], got["margin_usd"]), ("0.01", 1000.0, 100.0))
        self.assertEqual(self.q(usd="2001")["size"], "0.02")

    def test_a_fill_now_walks_the_book_and_is_bounded_by_the_slippage(self):
        got = self.q(size="0.02")
        # 0.01 at 100000 and 0.01 at 100100: 2001 for 0.02.
        self.assertEqual((got["price"], got["position_usd"], got["margin_usd"], got["fee_usd"]),
                         ("100050", 2001.0, 200.1, 0.8))
        self.assertEqual((got["worst_price"], got["slippage_pct"], got["tradeable"]), ("100500", 0.5, True))
        short = self.q(direction="short", size="0.02")
        self.assertEqual((short["price"], short["worst_price"]), ("99850", "99400.5"))
        for bad in ("0", "5.1", "-1"):
            self.assertIn("--slippage is a percent", self.refused(self.q, size="0.02", slippage=bad))

    def test_a_limit_is_put_on_the_tick_toward_the_owner_and_pays_the_maker_rate(self):
        got = self.q(size="0.02", limit="99999.97")
        self.assertEqual((got["limit_price"], got["price"], got["fee_usd"]), ("99999.9", "99999.9", 0.4))
        self.assertNotIn("worst_price", got)
        self.assertEqual(self.q(direction="short", size="0.02", limit="100000.01")["limit_price"], "100000.1")

    def test_under_the_smallest_order_is_refused_in_aster_s_own_terms(self):
        got = self.q(symbol="doge", usd="4.1", leverage=2)
        self.assertFalse(got["tradeable"])
        self.assertIn("Aster's smallest order is $5.00; this is $4.0000 once the size is rounded down to Aster's 1 DOGE "
                      "step", got["reasons"])
        self.assertIn("that is under Aster's smallest BTCUSDT order (0.001 BTC)", self.q(size="0.0004")["reasons"])

    def test_the_fill_limit_is_held_inside_aster_s_band_around_the_mark(self):
        got = self.q(size="0.01", slippage="5")
        # 100000 * 1.05 = 105000 is past the mark's band: 99950 * 1.05 = 104947.5.
        self.assertEqual(got["worst_price"], "104947.5")
        self.assertIn("Aster bounds orders near the mark price, so the fill limit is tighter than asked", got["warnings"])
        self.assertEqual(self.q(direction="short", size="0.01", slippage="5")["worst_price"], "94952.5")
        self.assertEqual(self.q(size="0.01", slippage="1")["warnings"], [])

    def test_the_liquidation_estimate_is_aster_s_isolated_formula(self):
        ep, lev, mmr = D("100050"), 10, D("0.004")
        hand = ep * (1 - D(1) / lev) / (1 - mmr)  # wallet = notional / leverage, cum 0
        self.assertEqual(str(hand)[:9], "90406.626")
        got = self.q(size="0.02")
        self.assertEqual((got["liquidation_price_est"], got["move_to_liquidation_pct"]), ("90406.6", 9.6))
        self.assertIn("Aster liquidates this position near $90406.6, a 9.6% move against it", got["liquidation_line"])
        short = self.q(direction="short", size="0.02")
        hand = D("99850") * (1 + D(1) / lev) / (1 + mmr)
        self.assertEqual(str(hand)[:10], "109397.410")
        self.assertEqual(short["liquidation_price_est"], "109397.5")

    def test_a_bigger_position_uses_its_own_bracket_and_its_cum(self):
        self.fake.account["availableBalance"] = "10000"
        got = self.q(size="0.6", leverage=20)
        q, notional, mmr, cum = D("0.6"), D("60287"), D("0.005"), D("50")
        hand = (notional / 20 + cum - notional) / (q * mmr - q)
        self.assertEqual(str(hand)[:9], "95850.335")
        self.assertEqual((got["liquidation_price_est"], got["max_leverage"], got["tradeable"]), ("95850.3", 50, True))
        self.assertIn("At 20x a 5.0% move against it loses the whole margin", got["warnings"])
        self.assertIn("Aster allows at most 25x on a BTCUSDT position this size", self.q(size="0.6", leverage=30)["reasons"])

    def test_too_little_free_margin_is_a_reason(self):
        self.fake.account["availableBalance"] = "50"
        got = self.q(margin="100")
        self.assertFalse(got["tradeable"])
        self.assertEqual(got["available_usd"], 50.0)
        self.assertIn("insufficient_margin: $50.00 is free at Aster, and this needs about $100.40", got["reasons"])

    def test_a_book_too_thin_or_an_order_past_aster_s_market_size_is_a_reason(self):
        self.assertIn("the book is too thin to fill that now", self.q(size="6")["reasons"])
        self.assertIn("Aster takes at most 1 BTC in one order filled now", self.q(size="1.5")["reasons"])

    def test_stops_on_the_right_side_are_priced_and_on_the_wrong_side_refused(self):
        got = self.q(size="0.02", stop_loss="95000", take_profit="110000")
        # (95000 - 100050) * 0.02 less two taker fees of 0.8004; (110000 - 100050) * 0.02 less the same.
        self.assertEqual((got["stop_loss"], got["loss_at_stop_usd"], got["take_profit"], got["gain_at_target_usd"]),
                         ("95000", 102.6, "110000", 197.4))
        self.assertTrue(got["tradeable"])
        self.assertIn("a stop loss at 100100 would trigger at once for a long",
                      self.q(size="0.02", stop_loss="100100")["reasons"])
        self.assertIn("a take profit at 99900 would trigger at once for a short",
                      self.q(direction="short", size="0.02", take_profit="99900")["reasons"])
        self.assertIn("the stop loss is past the liquidation price: Aster would liquidate first",
                      self.q(size="0.02", stop_loss="90000")["warnings"])

    def test_without_a_deposit_a_quote_still_prices_and_says_why_not(self):
        self.fake.deposited = False
        got = self.q(size="0.02")
        self.assertFalse(got["tradeable"])
        self.assertIn(self.a.NOT_DEPOSITED.replace(" Nothing was done", ""), got["reasons"])
        self.assertEqual((got["price"], got["available_usd"], got["fee_usd"], got["max_leverage"]),
                         ("100050", None, None, None))
        self.assertIsNone(got["liquidation_price_est"])
        self.assertIn("cannot be worked out", got["liquidation_line"])

    def test_without_a_key_a_quote_says_setup(self):
        self.vault.items.clear()
        self.a._CREDS.clear()
        got = self.q(size="0.02")
        self.assertIn(self.a.NEEDS_SETUP.replace(" Nothing was done", ""), got["reasons"])

    def test_a_market_not_trading_a_book_nobody_quotes_and_bad_leverage(self):
        self.assertIn("Aster has OLDUSDT SETTLING: it takes no new positions now", self.q(symbol="old", size="10")["reasons"])
        self.fake.books["ETHUSDT"]["bids"] = []
        self.assertIn("nobody is quoting ETHUSDT", self.refused(self.q, symbol="eth", direction="short", size="1"))
        for bad in ("2.5", "0", "x"):
            self.assertIn("--leverage", self.refused(self.q, size="0.02", leverage=bad))


class CardTest(AsterTest):
    def test_open_only_prepares_a_card_and_sends_nothing(self):
        out = self.prepare_open()
        self.assertEqual((out["done"], out["needsApproval"], out["action"], out["key"], out["chainId"],
                          out["expiresInMinutes"]), (False, True, "open", "k1", 8453, 30))
        typed = self.typed(out)
        self.assertEqual(typed["domain"], {"name": "asterdex.com", "version": "1", "chainId": 8453,
                                           "verifyingContract": s.checksum("0x" + "0" * 32 + "41737472")})
        self.assertEqual(typed["primaryType"], "VenueAction")
        self.assertEqual([f["name"] for f in typed["types"]["VenueAction"]],
                         ["action", "summary", "market", "side", "size", "leverage", "price", "stopLoss", "takeProfit",
                          "key", "detailsHash", "deadline"])
        m = typed["message"]
        self.assertEqual((m["action"], m["summary"], m["market"], m["side"], m["size"], m["leverage"], m["price"],
                          m["stopLoss"], m["takeProfit"], m["key"]),
                         ("open", "Open long 0.02 BTC @ 10x", "BTCUSDT", "long", "0.02", "10", "now, at worst 100500", "",
                          "", "k1"))
        self.assertTrue(0 <= int(m["deadline"]) - self.clock.time() <= 1800)
        # What the wallet signs is exactly what `confirm` checks.
        self.assertEqual(digest_of(typed), self.a.approval_digest(m))
        self.assertEqual(self.reading(out), {"Position": "$2,001.00 with $200.10 of your money",
                                             "Margin": "isolated: only this margin is at risk",
                                             "Liquidation": "near $90406.6", "Aster's fee": "about $0.80",
                                             "Fills": "now, at most 100500, or not at all"})
        self.assertTrue(out["card"].startswith(f'bevo-wallet sign-typed-data --data "$(cat {out["typedDataFile"]})" '
                                               "--chain-id 8453 --purpose "))
        self.assertTrue(out["card"].endswith("--idempotency-key k1"))
        self.assertEqual(out["check"], "bevo-read request k1 --route execute")
        self.assertIn(f"confirm --owner {OWNER} --key k1 --signature <SIGNATURE>", out["confirm"])
        self.assertEqual(self.pending("k1")["do"], "open")
        self.assertEqual([c for c in self.fake.calls if c.method != "GET"], [])

    def test_the_owners_signature_carries_out_exactly_the_card(self):
        out = self.confirm(self.prepare_open())
        self.assertEqual((out["done"], out["action"], out["outcome"], out["status"], out["filledSize"],
                          out["avgFillPrice"]), (True, "open", "filled", "filled", "0.02", "100050"))
        self.assertEqual((out["position"]["side"], out["position"]["size"]), ("long", "0.02"))
        self.assertEqual(len(self.posts("/fapi/v3/order")), 1)
        self.assertFalse(self.pending_path("k1").exists())

    def test_another_wallets_signature_does_nothing_and_the_card_still_waits(self):
        prepared = self.prepare_open()
        msg = self.refused(self.confirm, prepared, OTHER_KEY)
        self.assertEqual(msg, "the signature is not this wallet's over this exact action; nothing was done")
        self.assertIn("not this wallet's", self.refused(self.a.confirm, OWNER, "k1", "0x1234"))
        self.assertEqual(self.posts("/fapi/v3/order"), [])
        self.assertTrue(self.confirm(prepared)["done"])

    def test_details_edited_after_the_card_carry_out_nothing(self):
        prepared = self.prepare_open()
        sig = self.sign(prepared)
        pending = self.pending("k1")
        self.write_pending("k1", {**pending, "details": pending["details"].replace('"0.02"', '"0.5"')})
        self.assertIn("not this wallet's", self.refused(self.a.confirm, OWNER, "k1", sig))
        details = pending["details"].replace('"0.02"', '"0.5"')
        self.write_pending("k1", {**pending, "details": details,
                                  "detailsHash": "0x" + s.keccak(details.encode()).hex()})
        self.assertIn("not this wallet's", self.refused(self.a.confirm, OWNER, "k1", sig))
        self.assertEqual(self.posts("/fapi/v3/order"), [])

    def test_a_card_whose_summary_or_rows_no_longer_match_its_details_does_nothing_even_signed(self):
        self.prepare_open()
        pending = self.pending("k1")
        for edit in ({"summary": "Open long 0.02 BTC @ 1x"}, {"price": "now, at worst 200000"}):
            edited = {**pending, **edit}
            self.write_pending("k1", edited)
            sig = s.sign_digest(self.a.approval_digest(edited), OWNER_KEY)
            self.assertEqual(self.refused(self.a.confirm, OWNER, "k1", sig),
                             "what the card showed is not what would be done; nothing was done. Prepare it again and "
                             "file a new card")
        self.assertEqual(self.posts("/fapi/v3/order"), [])

    def test_an_approval_past_its_deadline_is_dropped(self):
        prepared = self.prepare_open()
        self.clock.skip(1801)
        self.assertIn("more than 30 minutes old", self.refused(self.confirm, prepared))
        self.assertFalse(self.pending_path("k1").exists())
        self.assertEqual(self.posts("/fapi/v3/order"), [])

    def test_another_wallets_pending_card_or_no_card_does_nothing(self):
        prepared = self.prepare_open()
        sig = self.sign(prepared)
        self.assertEqual(self.refused(self.a.confirm, OTHER, "k1", sig),
                         "what is waiting under this key is not this wallet's; nothing was done")
        self.assertIn("nothing is waiting for approval under this key", self.refused(self.a.confirm, OWNER, "k2", sig))
        self.assertTrue(self.pending_path("k1").exists())

    def test_two_keys_that_differ_only_by_a_colon_keep_their_own_cards(self):
        first = self.prepare_open(key="d1:open")
        self.prepare_open(key="d1_open", size="0.01")
        self.assertTrue(self.confirm(first)["done"])

    def test_a_row_too_long_for_the_card_is_refused(self):
        # Numbers are cut to 28 digits before they reach a card, so only a text row can be this long.
        args = {"symbol": "X" * 81, "size": "1", "slippage": "0.5", "limit": None}
        msg = self.refused(self.a.prepare, OWNER, "close", args, "k1", "close it", {})
        self.assertEqual(msg, "the card cannot show market whole; nothing was prepared")
        self.assertFalse(self.pending_path("k1").exists())

    def test_an_absurd_target_is_refused_not_a_crash(self):
        self.refused(self.prepare_open, take_profit="1e30")

    def test_the_summary_drops_extras_to_fit_80_and_cuts_a_base_that_cannot(self):
        fields = {"market": "BTCUSDT", "side": "long", "size": "0.001", "leverage": "10", "price": "limit 99000.5",
                  "stopLoss": "1" * 30, "takeProfit": "2" * 30}
        got = self.a.card_summary("open", fields, "en")
        self.assertEqual(got, "Open long 0.001 BTC @ 10x · limit 99000.5 · SL " + "1" * 30)
        self.assertLessEqual(len(got), 80)
        got = self.a.card_summary("open", {**fields, "size": "9" * 70}, "en")
        self.assertEqual(len(got), 80)
        self.assertTrue(got.startswith("Open long 999") and got.endswith("…"))

    def test_the_summary_in_korean_and_chinese(self):
        fields = {"market": "BTCUSDT", "side": "long", "size": "0.02", "leverage": "10", "price": "now, at worst 100500",
                  "stopLoss": "", "takeProfit": ""}
        self.assertEqual(self.a.card_summary("open", fields, "ko"), "BTC 0.02 롱 진입 · 10배")
        self.assertEqual(self.a.card_summary("open", fields, "zh"), "开多 0.02 BTC · 10倍")
        self.assertEqual(self.a.card_summary("open", fields, "fr"), "Open long 0.02 BTC @ 10x")
        stops = {"market": "BTCUSDT", "side": "short", "size": "all", "stopLoss": "95000", "takeProfit": "110000"}
        self.assertEqual(self.a.card_summary("set_stops", stops, "ko"), "BTC 숏 손절 95000 · 익절 110000 설정")
        self.assertEqual(self.a.card_summary("set_stops", stops, "zh"), "为 BTC 空仓设置止损 95000 · 止盈 110000")
        self.assertEqual(self.a.card_summary("close", {"market": "BTCUSDT", "size": "0.02", "price": "limit 1"}, "zh"),
                         "平仓 0.02 BTC · 限价 1")
        self.assertEqual(self.a.card_summary("cancel_orders", {"market": "all markets", "count": "3"}, "en"),
                         "Cancel all 3 orders")

    def test_the_card_is_in_the_owners_language_and_still_carries_out(self):
        self.butler.locale = "ko-KR"
        prepared = self.prepare_open()
        self.assertEqual(self.typed(prepared)["message"]["summary"], "BTC 0.02 롱 진입 · 10배")
        self.assertEqual(self.pending("k1")["lang"], "ko")
        self.assertTrue(self.confirm(prepared)["done"])

    def test_client_ids_keep_plain_keys_and_hash_the_rest_within_aster_s_rule(self):
        cid = self.a.client_id
        self.assertEqual((cid("k1"), cid("k1", "-sl"), cid("d1:open.0/x_y-z")), ("k1", "k1-sl", "d1:open.0/x_y-z"))
        self.assertEqual(cid("a" * 36), "a" * 36)
        for key, suffix in (("a" * 36, "-sl"), ("a" * 37, ""), ("duty key#1", ""), ("é", "-tp"), ("x" * 64, "-123456-sl")):
            got = cid(key, suffix)
            self.assertTrue(got.startswith("k-") and got.endswith(suffix), got)
            self.assertEqual(len(got), 36)
            self.assertRegex(got, ASTER_CLIENT_ID)
        self.assertNotEqual(cid("a" * 37), cid("a" * 38))
        self.assertEqual(cid("duty key#1"), cid("duty key#1"))

    def test_an_errand_key_is_short_and_plain(self):
        for bad in ("", "a b", "x" * 65, "k/1"):
            self.assertIn("--key is this errand's key", self.refused(self.a._file_key, bad))
        self.assertEqual(self.a._file_key("d1:open.0_a-b"), "d1_open_0_a-b")


class DutyCardTest(AsterTest):
    def setUp(self):
        super().setUp()
        self.a.IN_DUTY = True

    def test_a_duty_wallet_signs_its_card_at_once_and_it_is_carried_out(self):
        self.butler.auto = True
        out = self.a.main(["open", "--market", "BTC", "--side", "long", "--size", "0.02", "--worst-price", "100500",
                           "--leverage", "10", "--key", "d1:open:0"])
        self.assertEqual((out["done"], out["action"], out["outcome"]), (True, "open", "filled"))
        sign = next(c for c in self.butler.calls if c[1] == "sign-typed-data")
        self.assertEqual((opt(sign, "--chain-id"), opt(sign, "--idempotency-key"), sign[-1]),
                         ("8453", "d1:open:0", "--auto-execute"))
        self.assertEqual(self.platforms, [OWNER])

    def test_a_duty_whose_wallet_does_not_sign_by_itself_leaves_the_card_with_the_owner(self):
        out = self.a.main(["open", "--market", "BTC", "--side", "long", "--size", "0.02", "--worst-price", "100500",
                           "--leverage", "10", "--key", "d1:open:0"])
        self.assertEqual((out["done"], out["filed"], out["needsApproval"]), (False, True, True))
        self.assertIn("do not run `card`", out["next"])
        self.assertIn("d1:open:0", self.butler.cards)
        self.assertEqual(self.posts("/fapi/v3/order"), [])
        self.assertEqual(self.platforms, [])


class OpenTest(AsterTest):
    def test_the_first_open_goes_isolated_at_its_leverage_then_one_ioc_order_and_its_stops(self):
        out = self.confirm(self.prepare_open(stop_loss="95000", take_profit="110000"))
        self.assertEqual([c.path for c in self.fake.calls if c.method == "POST"],
                         ["/fapi/v3/multiAssetsMargin", "/fapi/v3/marginType", "/fapi/v3/leverage", "/fapi/v3/order",
                          "/fapi/v3/order", "/fapi/v3/order"])
        self.assertEqual(self.mine(self.posts("/fapi/v3/multiAssetsMargin")[0]), {"multiAssetsMargin": "false"})
        self.assertEqual(self.mine(self.posts("/fapi/v3/marginType")[0]), {"symbol": "BTCUSDT", "marginType": "ISOLATED"})
        self.assertEqual(self.mine(self.posts("/fapi/v3/leverage")[0]), {"symbol": "BTCUSDT", "leverage": "10"})
        order, sl, tp = self.calls("POST", "/fapi/v3/order")
        self.assertEqual(order.keys[:8], ["symbol", "side", "type", "timeInForce", "quantity", "price", "newClientOrderId",
                                          "newOrderRespType"])
        self.assertEqual(self.mine(order.params), {"symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT",
                                                   "timeInForce": "IOC", "quantity": "0.02", "price": "100500",
                                                   "newClientOrderId": "k1", "newOrderRespType": "RESULT"})
        self.assertEqual(self.mine(sl.params), {"symbol": "BTCUSDT", "side": "SELL", "type": "STOP_MARKET",
                                                "stopPrice": "95000", "workingType": "MARK_PRICE", "priceProtect": "TRUE",
                                                "newClientOrderId": "k1-sl", "closePosition": "true"})
        self.assertEqual(self.mine(tp.params), {**self.mine(sl.params), "type": "TAKE_PROFIT_MARKET",
                                                "stopPrice": "110000", "newClientOrderId": "k1-tp"})
        self.assertEqual((out["stopsPlaced"], out["feeUsd"], out["marginMode"], out["leverage"]),
                         (["stop loss", "take profit"], 0.8, "isolated", 10))
        self.assertTrue(self.vault.items[OWNER]["multiAssetsOff"])
        self.assertEqual((self.fake.multi_assets, self.fake.margin_type["BTCUSDT"], self.fake.leverage["BTCUSDT"]),
                         (False, "isolated", 10))

    def test_multi_asset_mode_goes_off_once_and_the_vault_remembers_it(self):
        self.confirm(self.prepare_open())
        self.a._CREDS.clear()
        self.fake.calls.clear()
        self.confirm(self.prepare_open(key="k2", size="0.01"))
        self.assertEqual(self.calls("GET", "/fapi/v3/multiAssetsMargin") + self.calls("POST", "/fapi/v3/multiAssetsMargin"), [])
        # Already isolated at 10x: neither is set again.
        self.assertEqual(self.posts("/fapi/v3/marginType") + self.posts("/fapi/v3/leverage"), [])

    def test_an_account_already_off_multi_asset_is_only_read(self):
        self.fake.multi_assets = False
        self.confirm(self.prepare_open())
        self.assertEqual(len(self.calls("GET", "/fapi/v3/multiAssetsMargin")), 1)
        self.assertEqual(self.posts("/fapi/v3/multiAssetsMargin"), [])
        self.assertTrue(self.vault.items[OWNER]["multiAssetsOff"])

    def test_the_same_key_answers_its_order_again_and_sends_nothing_new(self):
        self.confirm(self.prepare_open(stop_loss="95000"))
        posted = len([c for c in self.fake.calls if c.method == "POST"])
        again = self.confirm(self.prepare_open(stop_loss="95000"))
        self.assertEqual((again["replayed"], again["outcome"], again["order"]["clientOrderId"]), (True, "filled", "k1"))
        self.assertEqual(len([c for c in self.fake.calls if c.method == "POST"]), posted)

    def test_nothing_filled_inside_the_price_places_no_stops(self):
        self.fake.fill_nothing = True
        out = self.confirm(self.prepare_open(stop_loss="95000"))
        self.assertEqual((out["outcome"], out["status"], out["position"]), ("nothing filled", "expired", None))
        self.assertEqual(out["note"], "Nobody traded inside the agreed price; nothing moved. Quote again for a new price")
        self.assertEqual(len(self.posts("/fapi/v3/order")), 1)

    def test_a_market_aster_keeps_on_cross_is_traded_with_a_note(self):
        self.fake.margin_refusal = -4047
        out = self.confirm(self.prepare_open())
        self.assertEqual(out["marginMode"], "cross")
        self.assertEqual(out["notes"], ["BTCUSDT stays on cross margin: Aster changes it only with no open orders or "
                                        "position on the market"])
        self.assertEqual(out["outcome"], "filled")

    def test_no_need_to_change_is_isolated(self):
        self.fake.fail("POST", "/fapi/v3/marginType", -4046, "No need to change margin type.")
        out = self.confirm(self.prepare_open())
        self.assertEqual(out["marginMode"], "isolated")
        self.assertNotIn("notes", out)

    def test_a_stop_aster_refuses_is_a_note_and_the_other_is_placed(self):
        self.fake.fail("POST", "/fapi/v3/order", -2021, "Order would immediately trigger.", type="STOP_MARKET")
        out = self.confirm(self.prepare_open(stop_loss="95000", take_profit="110000"))
        self.assertEqual(out["stopsPlaced"], ["take profit"])
        self.assertEqual(out["notes"], ["the stop loss was not placed: Aster refused it: -2021 - Order would immediately "
                                        "trigger."])

    def test_an_order_answered_new_is_read_again_by_its_client_id(self):
        self.fake.answer_new = True
        out = self.confirm(self.prepare_open())
        self.assertEqual((out["outcome"], out["filledSize"]), ("filled", "0.02"))
        self.assertEqual(self.mine(self.calls("GET", "/fapi/v3/order")[-1].params),
                         {"symbol": "BTCUSDT", "origClientOrderId": "k1"})

    def test_a_limit_rests_gtc_and_post_only_is_gtx(self):
        prepared = self.prepare_open(worst_price=None, limit="99000")
        message = self.typed(prepared)["message"]
        self.assertEqual((message["price"], message["summary"]), ("limit 99000", "Open long 0.02 BTC @ 10x · limit 99000"))
        out = self.confirm(prepared)
        self.assertEqual((out["outcome"], out["status"]), ("resting", "open"))
        self.assertEqual(self.mine(self.posts("/fapi/v3/order")[0])["timeInForce"], "GTC")
        prepared = self.prepare_open(key="k2", worst_price=None, limit="98000", post_only=True)
        self.assertEqual(self.typed(prepared)["message"]["price"], "limit 98000, post-only")
        self.confirm(prepared)
        self.assertEqual(self.mine(self.posts("/fapi/v3/order")[1])["timeInForce"], "GTX")

    def test_an_open_off_the_steps_or_without_one_price_is_refused(self):
        self.assertIn("give --worst-price", self.refused(self.prepare_open, limit="99000"))
        self.assertIn("give --worst-price", self.refused(self.prepare_open, worst_price=None))
        self.assertIn("--size must be in steps of 0.001 BTC", self.refused(self.prepare_open, size="0.0215"))
        self.assertIn("the price must be in steps of 0.1", self.refused(self.prepare_open, worst_price="100500.05"))
        self.fake.account["availableBalance"] = "50"
        msg = self.refused(self.prepare_open)
        self.assertTrue(msg.startswith("this order is not tradeable now: insufficient_margin") and
                        msg.endswith("Nothing was prepared"), msg)
        self.assertEqual(os.listdir(self.home).count("pending-k1.json"), 0)


class OpenForTest(AsterTest):
    def setUp(self):
        super().setUp()
        self.a.IN_DUTY = True
        self.butler.auto = True

    def open(self, *extra, side="long", key="d1:open:0"):
        return self.a.main(["open", "--market", "BTC", "--side", side, "--margin", "100", "--leverage", "10",
                            "--key", key, *extra])

    def stops(self):
        return {o["type"]: o for o in (self.mine(c) for c in self.posts("/fapi/v3/order")) if o["type"] != "LIMIT"}

    def test_percent_stops_are_of_the_margin_by_default(self):
        out = self.open("--stop-loss-pct", "5", "--take-profit-pct", "10")
        self.assertEqual((out["done"], out["action"], out["outcome"]), (True, "open", "filled"))
        self.assertEqual(self.mine(self.posts("/fapi/v3/order")[0])["quantity"], "0.01")
        # 10x: 5% of the margin is a 0.5% move from the 100000 fill, 10% a 1% move.
        stops = self.stops()
        self.assertEqual((stops["STOP_MARKET"]["stopPrice"], stops["TAKE_PROFIT_MARKET"]["stopPrice"]), ("99500", "101000"))

    def test_percent_stops_of_the_price(self):
        self.open("--stop-loss-pct", "5", "--take-profit-pct", "10", "--pct-of", "price")
        stops = self.stops()
        self.assertEqual((stops["STOP_MARKET"]["stopPrice"], stops["TAKE_PROFIT_MARKET"]["stopPrice"]), ("95000", "110000"))

    def test_a_short_puts_its_stop_above_and_its_target_below(self):
        self.open("--stop-loss-pct", "5", "--take-profit-pct", "10", side="short")
        order = self.mine(self.posts("/fapi/v3/order")[0])
        self.assertEqual((order["side"], order["quantity"], order["price"]), ("SELL", "0.01", "99400.5"))
        stops = self.stops()
        # From the 99900 fill: up 0.5% and down 1%.
        self.assertEqual((stops["STOP_MARKET"]["stopPrice"], stops["TAKE_PROFIT_MARKET"]["stopPrice"]),
                         ("100399.5", "98901"))
        self.assertEqual({o["side"] for o in stops.values()}, {"BUY"})

    def test_a_stop_past_the_liquidation_estimate_is_refused(self):
        msg = self.refused(self.open, "--stop-loss-pct", "99")
        self.assertEqual(msg, "a stop at 90100 is past the estimated liquidation price (90361.4): it would never trigger. "
                              "Nothing was sent")
        self.assertEqual(self.posts("/fapi/v3/order"), [])

    def test_the_same_key_replays_its_order_before_any_quote(self):
        self.open("--take-profit-pct", "10")
        self.fake.account["availableBalance"] = "0"
        self.fake.calls.clear()
        again = self.open("--take-profit-pct", "10")
        self.assertEqual((again["done"], again["replayed"], again["outcome"]), (True, True, "filled"))
        self.assertEqual(again["note"], "this key already placed this order; nothing new was sent")
        self.assertEqual([c.path for c in self.fake.calls], ["/fapi/v3/order"])
        self.assertEqual(self.platforms, [OWNER])

    def test_usd_opens_that_size(self):
        self.a.main(["open", "--market", "BTC", "--side", "long", "--usd", "1000", "--leverage", "10", "--key", "d1:o"])
        self.assertEqual(self.mine(self.posts("/fapi/v3/order")[0])["quantity"], "0.01")

    def test_refusals_send_nothing(self):
        self.assertIn("not both", self.refused(self.open, "--stop-loss-pct", "5", "--stop-loss", "95000"))
        self.assertIn("give one of --margin or --usd", self.refused(self.open, "--usd", "100"))
        self.assertIn("give one way", self.refused(self.a.main, [
            "open", "--market", "BTC", "--side", "long", "--size", "0.01", "--worst-price", "100500", "--leverage", "10",
            "--stop-loss-pct", "3", "--key", "d1:o"]))
        self.fake.account["availableBalance"] = "5"
        msg = self.refused(self.open)
        self.assertTrue(msg.startswith("not opened: insufficient_margin") and msg.endswith("Nothing was sent"), msg)
        self.assertEqual(self.posts("/fapi/v3/order"), [])


class CloseTest(AsterTest):
    def setUp(self):
        super().setUp()
        self.fake.hold("BTCUSDT", "0.03", "100000")

    def close(self, key="c1", **kw):
        return self.confirm(self.a.close_position(OWNER, "BTC", key=key, **kw))

    def order(self, n=0):
        return self.mine(self.posts("/fapi/v3/order")[n])

    def test_closing_all_is_reduce_only_inside_the_bound_and_its_stops_come_off(self):
        sl = self.fake.rest("BTCUSDT", "SELL", "STOP_MARKET", stop="90000", close=True)
        tp = self.fake.rest("BTCUSDT", "SELL", "TAKE_PROFIT_MARKET", stop="120000", close=True)
        bid = self.fake.rest("BTCUSDT", "BUY", "LIMIT", price="95000", qty="0.01")
        prepared = self.a.close_position(OWNER, "BTC", key="c1")
        message = self.typed(prepared)["message"]
        self.assertEqual((message["summary"], message["size"], message["price"]), ("Close 0.03 BTC", "0.03", "now, within 0.5%"))
        out = self.confirm(prepared)
        self.assertEqual(self.order(), {"symbol": "BTCUSDT", "side": "SELL", "type": "LIMIT", "timeInForce": "IOC",
                                        "quantity": "0.03", "price": "99400.5", "reduceOnly": "true",
                                        "newClientOrderId": "c1", "newOrderRespType": "RESULT"})
        # 0.01 at 99900 and 0.02 at 99800 against an entry of 100000.
        self.assertEqual((out["outcome"], out["realizedPnlUsd"], out["feeUsd"], out["stopsCancelled"], out["position"]),
                         ("filled", -5.0, 1.2, 2, None))
        self.assertEqual(sorted(c.params["orderId"] for c in self.calls("DELETE", "/fapi/v3/order")), sorted([sl, tp]))
        self.assertEqual(next(o for o in self.fake.orders if str(o["orderId"]) == bid)["status"], "NEW")

    def test_part_by_size_or_percent_leaves_the_rest_and_its_stops(self):
        self.fake.rest("BTCUSDT", "SELL", "STOP_MARKET", stop="90000", close=True)
        out = self.close(size="0.01")
        self.assertEqual((self.order()["quantity"], out["stillOpen"]), ("0.01", "0.02"))
        self.assertNotIn("stopsCancelled", out)
        self.assertEqual(self.calls("DELETE", "/fapi/v3/order"), [])
        self.fake.hold("BTCUSDT", "0.03", "100000")
        self.close(key="c2", percent="50")
        self.assertEqual(self.order(1)["quantity"], "0.015")
        self.fake.hold("BTCUSDT", "0.03", "100000")
        self.close(key="c3", percent="100")
        self.assertEqual(self.order(2)["quantity"], "0.03")

    def test_a_short_buys_back_inside_the_bound(self):
        self.fake.hold("BTCUSDT", "-0.03", "100000")
        self.close()
        self.assertEqual((self.order()["side"], self.order()["price"]), ("BUY", "100500"))

    def test_a_limit_close_rests_gtc(self):
        out = self.close(limit="101000")
        self.assertEqual((self.order()["timeInForce"], self.order()["price"], self.order()["reduceOnly"]),
                         ("GTC", "101000", "true"))
        self.assertEqual((out["outcome"], out["stillOpen"]), ("resting", "0.03"))

    def test_nothing_filled_says_so(self):
        self.fake.fill_nothing = True
        self.assertEqual(self.close()["note"], "Nobody traded inside the bound; nothing moved")

    def test_more_than_held_or_nothing_held_is_refused_before_any_card(self):
        self.assertEqual(self.refused(self.a.close_position, OWNER, "BTC", size="0.05", key="c1"),
                         "the BTCUSDT position is 0.03; at most that can be closed. Nothing was done")
        self.assertIn("not both", self.refused(self.a.close_position, OWNER, "BTC", size="0.01", percent="50", key="c1"))
        for bad in ("0", "101"):
            self.assertIn("--percent is above 0", self.refused(self.a.close_position, OWNER, "BTC", percent=bad, key="c1"))
        self.assertIn("smallest BTCUSDT step", self.refused(self.a.close_position, OWNER, "BTC", size="0.0004", key="c1"))
        self.assertIn("there is no open ETHUSDT position", self.refused(self.a.close_position, OWNER, "ETH", key="c1"))
        self.assertFalse(self.pending_path("c1").exists())

    def test_a_full_close_run_again_with_its_key_answers_the_order_it_placed(self):
        args = dict(symbol="BTCUSDT", size="0.03", slippage="0.5", limit=None)
        self.a.close_position(OWNER, key="c1", place=True, **args)
        again = self.a.close_position(OWNER, key="c1", place=True, **args)
        self.assertEqual((again["replayed"], again["outcome"]), (True, "filled"))

    def test_a_partial_close_run_again_with_its_key_is_replayed(self):
        args = dict(symbol="BTCUSDT", size="0.01", slippage="0.5", limit=None)
        self.a.close_position(OWNER, key="c1", place=True, **args)
        again = self.a.close_position(OWNER, key="c1", place=True, **args)
        self.assertEqual((again["replayed"], again["outcome"]), (True, "filled"))
        self.assertEqual(len(self.posts("/fapi/v3/order")), 1)


class StopsTest(AsterTest):
    def setUp(self):
        super().setUp()
        self.fake.hold("BTCUSDT", "0.03", "100000")
        self.old_sl = self.fake.rest("BTCUSDT", "SELL", "STOP_MARKET", stop="90000", close=True, cid="old-sl")
        self.old_tp = self.fake.rest("BTCUSDT", "SELL", "TAKE_PROFIT_MARKET", stop="120000", close=True, cid="old-tp")

    def status(self, order_id):
        return next(o for o in self.fake.orders if str(o["orderId"]) == order_id)["status"]

    def test_a_new_stop_loss_replaces_only_the_stop_loss(self):
        prepared = self.a.set_stops(OWNER, "BTC", stop_loss="95000", key="s1")
        message = self.typed(prepared)["message"]
        self.assertEqual((message["action"], message["summary"], message["size"]),
                         ("set_stops", "Set SL 95000 on BTC long", "all"))
        out = self.confirm(prepared)
        self.assertEqual(out["cancelled"], [self.old_sl])
        self.assertEqual((self.status(self.old_sl), self.status(self.old_tp)), ("CANCELED", "NEW"))
        placed = self.mine(self.posts("/fapi/v3/order")[0])
        self.assertEqual((placed["type"], placed["side"], placed["stopPrice"], placed["closePosition"],
                          placed["workingType"]), ("STOP_MARKET", "SELL", "95000", "true", "MARK_PRICE"))
        self.assertRegex(placed["newClientOrderId"], r"^s1-\d{6}-sl$")
        self.assertEqual(out["placed"][0]["trigger"], "95000")

    def test_clear_cancels_both_and_places_nothing(self):
        prepared = self.a.set_stops(OWNER, "BTC", clear=True, key="s1")
        self.assertEqual(self.typed(prepared)["message"]["summary"], "Remove SL and TP on BTC long")
        out = self.confirm(prepared)
        self.assertEqual((sorted(out["cancelled"]), out["placed"]), (sorted([self.old_sl, self.old_tp]), []))
        self.assertEqual(self.posts("/fapi/v3/order"), [])

    def test_a_trigger_on_the_wrong_side_of_the_mark_is_refused(self):
        self.assertEqual(self.refused(self.a.set_stops, OWNER, "BTC", stop_loss="100000", key="s1"),
                         "a stop loss at 100000 would trigger at once: the BTCUSDT mark price is 99950")
        self.assertIn("take profit at 99000 would trigger", self.refused(self.a.set_stops, OWNER, "BTC",
                                                                       take_profit="99000", key="s1"))
        self.fake.hold("BTCUSDT", "-0.03", "100000")
        self.assertIn("would trigger at once", self.refused(self.a.set_stops, OWNER, "BTC", stop_loss="99000", key="s1"))
        self.assertIn("give --stop-loss", self.refused(self.a.set_stops, OWNER, "BTC", key="s1"))

    def test_a_position_that_changed_direction_since_the_card_gets_nothing(self):
        cleared = self.a.set_stops(OWNER, "BTC", clear=True, key="s1")
        stop = self.a.set_stops(OWNER, "BTC", stop_loss="95000", key="s2")
        self.fake.hold("BTCUSDT", "-0.03", "100000")
        self.assertEqual(self.refused(self.confirm, cleared),
                         "the BTCUSDT position is now a short, not the long the card covered; nothing was done")
        self.assertIn("would trigger at once", self.refused(self.confirm, stop))
        self.assertEqual(self.calls("DELETE", "/fapi/v3/order") + self.calls("POST", "/fapi/v3/order"), [])

    def test_a_stop_on_part_of_the_position_is_reduce_only_for_that_much(self):
        prepared = self.a.set_stops(OWNER, "BTC", stop_loss="95000", percent="50", key="s1")
        self.assertEqual(self.typed(prepared)["message"]["size"], "0.015")
        self.confirm(prepared)
        placed = self.mine(self.posts("/fapi/v3/order")[0])
        self.assertEqual((placed["quantity"], placed["reduceOnly"]), ("0.015", "true"))
        self.assertNotIn("closePosition", placed)
        self.assertIn("covers at most", self.refused(self.a.set_stops, OWNER, "BTC", stop_loss="95000", quantity="0.04",
                                                     key="s2"))


class CancelTest(AsterTest):
    def setUp(self):
        super().setUp()
        self.first = self.fake.rest("BTCUSDT", "BUY", "LIMIT", price="99000", qty="0.01")
        self.second = self.fake.rest("BTCUSDT", "BUY", "LIMIT", price="98000", qty="0.01")
        self.stop = self.fake.rest("BTCUSDT", "SELL", "STOP_MARKET", stop="90000", close=True, cid="my-sl")
        self.eth = self.fake.rest("ETHUSDT", "SELL", "LIMIT", price="3500", qty="1")

    def test_several_on_a_market_asks_which_and_never_lists_a_stop(self):
        out = self.a.cancel_prepare(OWNER, market="BTC", key="x1")
        self.assertEqual((out["done"], out["choose"]), (False, True))
        self.assertEqual([o["orderId"] for o in out["orders"]], [self.first, self.second])
        self.assertFalse(self.pending_path("x1").exists())

    def test_all_takes_every_order_but_the_stops_on_one_card(self):
        prepared = self.a.cancel_prepare(OWNER, everything=True, key="x1")
        message = self.typed(prepared)["message"]
        self.assertEqual((message["action"], message["market"], message["count"], message["summary"]),
                         ("cancel_orders", "all markets", "3", "Cancel all 3 orders"))
        self.assertLessEqual(len(self.reading(prepared)["Orders"]), 80)
        out = self.confirm(prepared)
        self.assertEqual(out["cancelled"], [self.first, self.second, self.eth])
        self.assertEqual(next(o for o in self.fake.orders if str(o["orderId"]) == self.stop)["status"], "NEW")

    def test_one_order_on_a_market_or_named_is_one_card(self):
        prepared = self.a.cancel_prepare(OWNER, market="ETH", key="x1")
        message = self.typed(prepared)["message"]
        self.assertEqual((message["action"], message["orderId"], message["summary"]),
                         ("cancel", self.eth, "Cancel one ETH order"))
        self.assertEqual(self.confirm(prepared)["cancelled"], [self.eth])
        named = self.a.cancel_prepare(OWNER, order_id="my-sl", key="x2")
        self.assertEqual(self.typed(named)["message"]["orderId"], self.stop)

    def test_an_order_not_open_or_no_order_at_all_is_a_note(self):
        out = self.a.cancel_prepare(OWNER, order_id="999", key="x1")
        self.assertTrue(out["done"])
        self.assertIn("order 999 is not open at Aster", out["note"])
        self.fake.orders.clear()
        self.assertEqual(self.a.cancel_prepare(OWNER, market="BTC", key="x1")["note"],
                         "no order is open there; nothing to cancel")
        self.assertIn("give --order-id, --market or --all", self.refused(self.a.cancel_prepare, OWNER, key="x1"))

    def test_orders_already_gone_are_said_and_anything_else_is_raised(self):
        next(o for o in self.fake.orders if str(o["orderId"]) == self.first)["status"] = "FILLED"
        self.fake.fail("DELETE", "/fapi/v3/order", -2013, "Order does not exist.", orderId=self.second)
        out = self.a.cancel_orders(OWNER, [{"symbol": "BTCUSDT", "orderId": o} for o in (self.first, self.second)]
                                   + [{"symbol": "ETHUSDT", "orderId": self.eth}])
        self.assertEqual(out, {"cancelled": [self.eth], "alreadyGone": [self.first, self.second]})
        self.fake.fail("DELETE", "/fapi/v3/order", -1021, "Timestamp outside the recvWindow.")
        self.assertIn("-1021", self.refused(self.a.cancel_orders, OWNER, [{"symbol": "BTCUSDT", "orderId": self.stop}]))


class SetupTest(AsterTest):
    APPROVED = False

    def card(self):
        return next(c for c in self.butler.cards.values())

    def test_the_new_key_is_kept_before_the_card_and_a_lapsed_card_posts_nothing(self):
        out = self.a.setup(OWNER)
        self.assertEqual((out["done"], out["lapsed"]), (False, True))
        self.assertTrue(out["key"].startswith("aster:setup:"))
        kept = self.vault.items[OWNER]
        self.assertEqual((kept["approved"], kept["address"]), (False, s.address_of(kept["key"])))
        self.assertLess(self.log.index(("vault", "set")), self.log.index(("butler", "bevo-wallet sign-typed-data")))
        self.assertEqual(self.posts("/fapi/v3/registerAndApproveAgent"), [])
        self.a.setup(OWNER)
        self.assertEqual(self.vault.items[OWNER]["key"], kept["key"])
        self.assertEqual(len(self.vault.sets), 1)
        self.assertEqual(len({c["typed"]["message"]["msg"].split("agentAddress=")[1][:42]
                              for c in self.butler.cards.values()}), 1)

    def test_a_card_signed_in_time_registers_the_key_with_exactly_aster_s_fields(self):
        self.butler.card_signer = OWNER_KEY
        out = self.a.setup(OWNER)
        kept = self.vault.items[OWNER]
        self.assertEqual((out["done"], out["agentAddress"], kept["approved"]), (True, kept["address"], True))
        card = self.card()
        self.assertEqual(card["typed"]["domain"], s.aster_domain(56))
        self.assertEqual((card["typed"]["primaryType"], opt(card["argv"], "--chain-id"), card["argv"][-1]),
                         ("Message", "56", "--json"))
        reading = json.loads(opt(card["argv"], "--reading"))
        self.assertEqual((reading["Allows"], reading["Cannot"]), ("Aster futures trading only", "withdraw, or trade Aster spot"))
        call = self.calls("POST", "/fapi/v3/registerAndApproveAgent")[0]
        self.assertEqual(call.keys, ["user", "nonce", "agentName", "agentAddress", "expired", "signatureChainId",
                                     "signature", "canSpotTrade", "canPerpTrade", "canWithdraw"])
        q = call.params
        self.assertEqual((q["user"], q["agentAddress"], q["agentName"], q["expired"], q["signatureChainId"],
                          q["canSpotTrade"], q["canPerpTrade"], q["canWithdraw"], q["signature"]),
                         (s.checksum(OWNER), kept["address"], kept["name"], str(kept["expiresMs"]), "56", "false",
                          "true", "false", card["signature"]))
        self.assertEqual(card["typed"]["message"]["msg"], "&".join(f"{k}={q[k]}" for k in REGISTER_ORDER))
        self.assertTrue(self.a.key_status(OWNER)["ready"])

    def test_a_key_already_set_up_and_listed_is_left_alone(self):
        self.approved()
        out = self.a.setup(OWNER)
        self.assertEqual((out["done"], out["alreadySetUp"], out["agentAddress"]), (True, True, AGENT))
        self.assertEqual((self.butler.cards, self.vault.sets), ({}, []))

    def test_a_key_aster_no_longer_lists_or_a_renewal_gets_a_new_key(self):
        self.approved(listed=False)
        self.a.setup(OWNER)
        self.assertNotEqual(self.vault.items[OWNER]["address"], AGENT)
        self.assertNotIn("multiAssetsOff", self.vault.items[OWNER])
        self.approved()
        self.butler.card_signer = OWNER_KEY
        out = self.a.setup(OWNER, renew=True)
        self.assertNotEqual(out["agentAddress"], AGENT)
        self.assertEqual(len(self.fake.agents[OWNER]), 2)

    def test_a_signature_from_another_wallet_or_a_declined_card_posts_nothing(self):
        self.butler.card_signer = OTHER_KEY
        self.assertEqual(self.refused(self.a.setup, OWNER),
                         "that signature is not this wallet's over the key approval; nothing was sent")
        self.butler.card_signer = "rejected"
        self.assertIn("the owner's card was rejected", self.refused(self.a.setup, OWNER))
        self.butler.sign_answer = lambda argv: {"status": "refused", "error": "no wallet"}
        self.assertIn("the card could not be filed (no wallet)", self.refused(self.a.setup, OWNER))
        self.assertEqual(self.posts("/fapi/v3/registerAndApproveAgent"), [])
        self.assertFalse(self.vault.items[OWNER]["approved"])

    def test_a_duty_signs_at_once_and_keeps_the_key_as_the_dutys_unless_on_the_main_wallet(self):
        self.a.IN_DUTY = True
        self.butler.auto = True
        out = self.a.main(["setup"])
        self.assertTrue(out["done"])
        self.assertEqual({args for _, args, _ in self.vault.sets}, {("--duty",)})
        self.assertEqual(self.butler.cards, {})
        self.vault.items.clear()
        self.vault.sets.clear()
        self.a._CREDS.clear()
        self.butler.scope = "main"
        self.a._SIGNER.clear()
        self.assertEqual(self.a.main(["status"])["walletScope"], "main")
        self.a.main(["setup"])
        self.assertEqual({args for _, args, _ in self.vault.sets}, {()})

    def test_status_says_the_next_step(self):
        self.assertEqual(self.a.key_status(OWNER)["action"], "setup")
        self.approved()
        got = self.a.key_status(OWNER)
        self.assertEqual((got["action"], got["ready"], got["availableUsd"], got["equityUsd"], got["agentAddress"]),
                         ("ready", True, 1000.0, 1000.0, AGENT))
        self.assertNotIn("renewSoon", got)
        self.fake.deposited = False
        self.assertEqual(self.a.key_status(OWNER)["action"], "deposit")
        self.fake.deposited = True
        self.fake.agents.clear()
        self.assertEqual(self.a.key_status(OWNER)["todo"], "Aster no longer takes the key: `setup`")
        self.approved(days=10)
        self.assertIn("setup --renew", self.a.key_status(OWNER)["renewSoon"])
        self.approved(days=-1)
        self.assertEqual(self.a.key_status(OWNER)["todo"], "The trading key has expired: `setup` for a new one")


class WithdrawTest(AsterTest):
    def action_sig(self, prepared, key=OWNER_KEY):
        message = self.typed(prepared)["message"]
        return s.sign_digest(s.typed_digest(ACTION_DOMAIN, "Action", ACTION_FIELDS, message), key)

    def test_more_than_can_come_out_or_no_more_than_the_fee_is_refused(self):
        self.fake.account.update(maxWithdrawAmount="80.555", totalWalletBalance="100")
        self.assertEqual(self.refused(self.a.withdraw, OWNER, "90", "w1"),
                         "at most 80.55 USDT can come out of Aster now (the rest backs open positions or orders). "
                         "Nothing was done")
        for amount in ("0.5", "0.4"):
            self.assertEqual(self.refused(self.a.withdraw, OWNER, amount, "w1"),
                             "Aster takes a 0.5 USDT fee out of a withdrawal, so it must be more than that. Nothing was done")
        self.assertFalse(self.pending_path("w1").exists())

    def test_all_asks_for_aster_s_own_most_unrounded(self):
        self.fake.account.update(maxWithdrawAmount="80.555")
        out = self.a.withdraw(OWNER, None, "w1")
        self.assertEqual((self.typed(out)["message"]["amount"], out["receiveUsdt"]), ("80.555", "80.055"))
        self.fake.account.update(maxWithdrawAmount="0.5")
        self.assertIn("must be more than that", self.refused(self.a.withdraw, OWNER, None, "w2"))
        for argv in ([], ["--amount", "5", "--all"]):
            self.assertIn("exactly one", self.refused(self.a.main, ["withdraw", "--owner", OWNER, *argv, "--key", "w3"]))
        self.fake.account.update(maxWithdrawAmount="80.555")
        self.assertEqual(self.a.main(["withdraw", "--owner", OWNER, "--all", "--key", "w4"])["amountUsdt"], "80.555")

    def test_the_first_card_is_aster_s_withdraw_action(self):
        out = self.a.withdraw(OWNER, "100", "w1")
        typed = self.typed(out)
        self.assertEqual((typed["domain"], typed["primaryType"], out["chainId"]), (ACTION_DOMAIN, "Action", 56))
        self.assertEqual([(f["name"], f["type"]) for f in typed["types"]["Action"]], ACTION_FIELDS)
        m = typed["message"]
        self.assertEqual({k: v for k, v in m.items() if k != "nonce"},
                         {"type": "Withdraw", "destination": s.checksum(OWNER), "destination Chain": "BSC",
                          "token": "USDT", "amount": "100", "fee": "0.5", "aster chain": "Mainnet"})
        self.assertEqual((out["amountUsdt"], out["feeUsdt"], out["receiveUsdt"]), ("100", "0.5", "99.5"))
        self.assertEqual((self.pending("w1")["do"], self.pending("w1")["attempts"]), ("withdraw", 0))
        self.assertEqual([c for c in self.fake.calls if c.method == "POST"], [])

    def test_confirm_files_the_second_card_and_sends_exactly_what_was_signed(self):
        prepared = self.a.withdraw(OWNER, "100", "w1")
        action = self.typed(prepared)["message"]
        sig = self.action_sig(prepared)
        self.butler.card_signer = OWNER_KEY
        out = self.a.confirm(OWNER, "w1", sig)
        self.assertEqual((out["done"], out["withdrawId"], out["receiveUsdt"], out["amountUsdt"]),
                         (True, "7001", "99.5", "100"))
        card = self.butler.cards["w1:send:1"]
        self.assertEqual((card["typed"]["domain"], card["typed"]["primaryType"], opt(card["argv"], "--chain-id")),
                         (s.aster_domain(1666), "Message", "1666"))
        call = self.calls("POST", "/aster-chain/v3/perp/user-withdraw")[0]
        self.assertEqual(call.keys, WITHDRAW_KEYS)
        q = call.params
        self.assertEqual((q["chainId"], q["asset"], q["amount"], q["fee"], q["receiver"], q["userNonce"],
                          q["signatureType"], q["userSignature"], q["user"], q["signature"]),
                         ("56", "USDT", "100", "0.5", s.checksum(OWNER), action["nonce"], "EOA", sig, s.checksum(OWNER),
                          card["signature"]))
        self.assertEqual(card["typed"]["message"]["msg"], call.body.rsplit("&signature=", 1)[0])
        self.assertFalse(self.pending_path("w1").exists())
        self.assertIn("nothing is waiting", self.refused(self.a.confirm, OWNER, "w1", sig))
        self.assertEqual(len(self.fake.withdrawals), 1)

    def test_another_wallets_signature_files_no_second_card(self):
        prepared = self.a.withdraw(OWNER, "100", "w1")
        self.assertEqual(self.refused(self.a.confirm, OWNER, "w1", self.action_sig(prepared, OTHER_KEY)),
                         "the signature is not this wallet's over this withdrawal; nothing was done")
        self.assertEqual((self.butler.cards, self.pending("w1")["attempts"]), ({}, 0))

    def test_a_lapsed_second_card_keeps_the_withdrawal_and_the_next_confirm_files_a_new_one(self):
        prepared = self.a.withdraw(OWNER, "100", "w1")
        sig = self.action_sig(prepared)
        out = self.a.confirm(OWNER, "w1", sig)
        self.assertEqual((out["done"], out["lapsed"]), (False, True))
        self.assertEqual(self.pending("w1")["attempts"], 1)
        self.a.confirm(OWNER, "w1", sig)
        self.assertEqual(self.pending("w1")["attempts"], 2)
        self.butler.card_signer = OWNER_KEY
        self.assertTrue(self.a.confirm(OWNER, "w1", sig)["done"])
        self.assertEqual(sorted(self.butler.cards), ["w1:send:1", "w1:send:2", "w1:send:3"])
        self.assertEqual(len(self.fake.withdrawals), 1)

    def test_a_second_signature_from_another_wallet_sends_nothing(self):
        prepared = self.a.withdraw(OWNER, "100", "w1")
        self.butler.card_signer = OTHER_KEY
        self.assertEqual(self.refused(self.a.confirm, OWNER, "w1", self.action_sig(prepared)),
                         "the second signature is not this wallet's over the withdrawal; nothing was sent")
        self.assertEqual(self.fake.withdrawals, [])

    def test_a_withdrawal_already_sent_is_answered_again_and_never_resent(self):
        prepared = self.a.withdraw(OWNER, "100", "w1")
        self.write_pending("w1", {**self.pending("w1"), "withdrawId": "7001", "hash": "0xab"})
        out = self.a.confirm(OWNER, "w1", self.action_sig(prepared))
        self.assertEqual((out["replayed"], out["withdrawId"], out["hash"]), (True, "7001", "0xab"))
        self.assertEqual((self.butler.cards, self.fake.withdrawals), ({}, []))

    def test_an_old_approval_is_dropped(self):
        prepared = self.a.withdraw(OWNER, "100", "w1")
        self.clock.skip(1801)
        self.assertIn("more than 30 minutes old", self.refused(self.a.confirm, OWNER, "w1", self.action_sig(prepared)))
        self.assertFalse(self.pending_path("w1").exists())

    def test_a_duty_withdraws_with_both_signatures_hands_free(self):
        self.a.IN_DUTY = True
        self.butler.auto = True
        out = self.a.main(["withdraw", "--amount", "100", "--key", "w1"])
        self.assertEqual((out["done"], out["withdrawId"]), (True, "7001"))
        self.assertEqual(self.platforms, [OWNER])


class DepositTest(AsterTest):
    def test_a_deposit_is_one_card_sending_usdt_to_aster_s_vault_on_bnb_chain(self):
        self.bsc = D("100")
        out = self.a.deposit(OWNER, "25.5", "dep1")
        self.assertEqual((out["done"], out["needsApproval"], out["walletUsdt"], out["amountUsdt"]), (False, True, "100", "25.5"))
        data = opt(out["card"].split(), "--data")
        self.assertEqual(out["card"], f"bevo-wallet send-transaction --chain-id 56 --to {self.a.BSC_USDT} --data {data} "
                                      "--idempotency-key dep1")
        self.assertEqual(data[:10], "0xa9059cbb")
        self.assertEqual("0x" + data[34:74], self.a.DEPOSIT_VAULT.lower())
        self.assertEqual(int(data[74:], 16), 25_500_000_000_000_000_000)
        self.assertEqual(len(data), 2 + 8 + 64 + 64)
        self.assertEqual(self.butler.sends, [])

    def test_a_wallet_without_the_usdt_or_an_amount_finer_than_usdt_is_refused(self):
        self.bsc = D("10")
        msg = self.refused(self.a.deposit, OWNER, "25.5", "dep1")
        self.assertTrue(msg.startswith("wallet_short: this wallet holds 10 USDT on BNB Chain, less than 25.5"), msg)
        self.bsc = D("100")
        self.assertIn("more decimals than USDT", self.refused(self.a.deposit, OWNER, "1.0000000000000000001", "dep1"))
        self.assertIn("--key", self.refused(self.a.deposit, OWNER, "5", "bad key"))

    def test_an_unreadable_bnb_chain_still_prepares_the_send(self):
        self.bsc = None
        self.assertIsNone(self.a.deposit(OWNER, "5", "dep1")["walletUsdt"])

    def test_a_duty_sends_it_itself(self):
        self.a.IN_DUTY = True
        self.butler.auto = True
        self.bsc = D("100")
        out = self.a.deposit(OWNER, "25", "dep1")
        self.assertTrue(out["done"])
        send = self.butler.sends[0]
        self.assertEqual((send[:2], opt(send, "--chain-id"), opt(send, "--to"), opt(send, "--idempotency-key"), send[-1]),
                         (["bevo-wallet", "send-transaction"], "56", self.a.BSC_USDT, "dep1", "--auto-execute"))

    def test_the_bnb_chain_balance_is_a_balance_of_call(self):
        bodies = []

        class Reply(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(req, timeout=None):
            bodies.append(json.loads(req.data))
            return Reply(json.dumps({"jsonrpc": "2.0", "id": 1, "result": hex(12_500_000_000_000_000_000)}).encode())
        with mock.patch("urllib.request.urlopen", urlopen):
            self.assertEqual(self.real["_usdt_on_bsc"](OWNER), D("12.5"))
        call = bodies[0]["params"][0]
        self.assertEqual((call["to"], call["data"]), (self.a.BSC_USDT, "0x70a08231" + "0" * 24 + OWNER[2:]))
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            self.assertIsNone(self.real["_usdt_on_bsc"](OWNER))


class ReadyTest(AsterTest):
    def setUp(self):
        super().setUp()
        self.a.IN_DUTY = True
        self.butler.auto = True

    def ready(self, need="50", deposit=None, key="d1:setup"):
        return self.a.ready(OWNER, need, deposit, key)

    def broke(self):
        self.fake.account["availableBalance"] = "0"

    def mk(self, kind, attempt, key="d1:setup"):
        return self.a._money_key(OWNER, key, kind, attempt)

    def keys(self, argvs):
        return [opt(a, "--idempotency-key") for a in argvs]

    def slot(self, key="d1:setup"):
        return json.loads(pathlib.Path(self.a.READY_FILE).read_text())[f"{OWNER}:{key}"]

    def base_usdc(self, amount, wallet_id="w-duty"):
        self.butler.wallets = [{"walletId": wallet_id, "address": s.checksum(OWNER), "status": "active",
                                "balances": [{"chainId": 8453, "symbol": "USDC", "amount": amount},
                                             {"chainId": 1, "symbol": "USDC", "amount": "99"}]}]

    def test_setup_comes_first_and_a_card_the_wallet_does_not_sign_is_setup_card(self):
        self.vault.items.clear()
        self.fake.agents.clear()
        self.a._CREDS.clear()
        self.butler.auto = False
        got = self.ready()
        self.assertEqual(got["status"], "setup_card")
        self.assertIn("not approved within about 2 minutes", got["why"])
        self.butler.auto = True
        self.assertEqual(self.ready()["status"], "ready")
        self.assertEqual(len(self.posts("/fapi/v3/registerAndApproveAgent")), 1)

    def test_a_key_with_a_day_left_is_renewed(self):
        self.approved(days=0.5)
        self.assertEqual(self.ready()["status"], "ready")
        self.assertNotEqual(self.vault.items[OWNER]["address"], AGENT)

    def test_enough_free_is_ready_and_nothing_moves(self):
        got = self.ready()
        self.assertEqual(got, {"status": "ready", "availableUsd": 1000.0, "needUsd": 50.0})
        self.assertEqual((self.butler.sends, self.butler.trades), ([], []))

    def test_usdt_already_on_bnb_chain_is_sent_hands_free_once_then_only_read(self):
        self.broke()
        self.bsc = D("100")
        got = self.ready()
        self.assertEqual((got["status"], got["depositUsd"]), ("depositing", 51.0))
        send = self.butler.sends[0]
        self.assertEqual(send, ["bevo-wallet", "send-transaction", "--chain-id", "56", "--to", self.a.BSC_USDT, "--data",
                                self.a._transfer_data(D("51")), "--idempotency-key", self.mk("deposit", 0), "--auto-execute"])
        self.assertEqual(self.ready()["status"], "crediting")
        self.fake.account["availableBalance"] = "51"
        self.assertEqual(self.ready()["status"], "ready")
        self.assertEqual(self.ready()["status"], "ready")
        self.assertEqual((len(self.butler.sends), self.platforms), (1, [OWNER]))

    def test_in_a_chat_the_send_is_a_card(self):
        self.a.IN_DUTY = False
        self.broke()
        self.bsc = D("100")
        self.assertEqual(self.ready()["status"], "deposit_card")
        self.assertNotIn("--auto-execute", self.butler.sends[0])
        self.assertEqual(self.ready()["status"], "deposit_card")
        self.assertEqual(len(self.butler.sends), 1)

    def test_each_fate_of_a_sent_deposit(self):
        self.broke()
        self.bsc = D("100")
        self.ready()
        key = self.mk("deposit", 0)
        for row, status in (({"state": "manual", "approvalStatus": "pending"}, "deposit_card"),
                            ({"state": "pending"}, "depositing"), ({}, "depositing"),
                            ({"state": "manual", "approvalStatus": "rejected"}, "deposit_failed"),
                            ({"state": "refused"}, "deposit_failed"),
                            ({"state": "manual", "approvalStatus": "confirmed"}, "crediting")):
            self.butler.ledger[key] = row
            self.assertEqual(self.ready()["status"], status, row)
        self.assertEqual(len(self.butler.sends), 1)

    def test_an_executed_row_older_than_the_send_is_another_send_and_a_new_key_goes(self):
        self.broke()
        self.bsc = D("100")
        self.ready()
        self.butler.ledger[self.mk("deposit", 0)] = {"state": "executed", "updatedAt": "2020-01-01T00:00:00Z"}
        self.assertEqual(self.ready()["status"], "depositing")
        self.assertEqual((self.slot()["sent"], self.slot()["attempt"]), (None, 1))
        self.ready()
        self.assertEqual(self.keys(self.butler.sends), [self.mk("deposit", 0), self.mk("deposit", 1)])

    def test_a_card_withdrawn_for_a_top_up_waits_for_funds_and_tries_a_new_key(self):
        self.broke()
        self.bsc = D("100")
        self.ready()
        self.butler.ledger[self.mk("deposit", 0)] = {"state": "manual", "approvalStatus": "superseded",
                                                     "approvalWithdrawnBy": "pocket_top_up"}
        self.assertEqual(self.ready()["status"], "waiting_funds")
        self.ready()
        self.assertEqual(self.keys(self.butler.sends), [self.mk("deposit", 0), self.mk("deposit", 1)])

    def test_a_credited_deposit_that_is_not_enough_or_never_credited_is_short(self):
        self.broke()
        self.bsc = D("100")
        self.assertEqual(self.ready(deposit="20")["depositUsd"], 20.0)
        self.fake.account["availableBalance"] = "20"
        got = self.ready(deposit="20")
        self.assertEqual((got["status"], got["why"]), ("short", "the deposit arrived, and the account is still short"))
        self.fake.account["availableBalance"] = "0"
        self.assertEqual(self.ready(deposit="20")["status"], "crediting")
        self.clock.skip(31 * 60)
        got = self.ready(deposit="20")
        self.assertEqual((got["status"], got["why"]), ("short", "the deposit was sent and Aster has not credited it"))
        self.assertEqual(len(self.butler.sends), 1)

    def test_base_usdc_is_moved_to_the_wallets_own_bnb_chain_usdt_then_sent(self):
        self.broke()
        self.base_usdc("60")
        self.assertEqual(self.ready()["status"], "bridging")
        self.assertEqual(self.butler.trades[0], ["acp", "trade", "--token-in", "usdc", "--amount-in", "51.51",
                                                 "--token-out", "usdt", "--chain-in", "8453", "--chain-out", "56",
                                                 "--idempotency-key", self.mk("bridge", 0), "--wallet", "w-duty"])
        self.assertEqual(self.ready()["status"], "bridging")
        self.bsc = D("50.8")
        got = self.ready()
        self.assertEqual((got["status"], got["depositUsd"]), ("depositing", 50.8))
        self.assertEqual((len(self.butler.trades), self.keys(self.butler.sends)), (1, [self.mk("deposit", 0)]))
        self.assertNotIn("--recipient", self.butler.trades[0])

    def test_a_wallet_row_without_an_id_bridges_without_wallet(self):
        self.broke()
        self.base_usdc("60", wallet_id=None)
        self.ready()
        self.assertNotIn("--wallet", self.butler.trades[0])

    def test_each_fate_of_a_bridge(self):
        self.broke()
        self.base_usdc("60")
        self.butler.auto = False
        self.assertEqual(self.ready()["status"], "deposit_card")
        self.bsc = D("5")  # dust while the bridge waits on its card is not sent
        self.assertEqual(self.ready()["status"], "deposit_card")
        self.assertEqual(self.butler.sends, [])
        key = self.mk("bridge", 0)
        self.butler.ledger[key] = {"state": "manual", "approvalStatus": "expired"}
        got = self.ready()
        self.assertEqual((got["status"], got["why"]), ("deposit_failed", "the move to BNB Chain was declined or failed"))
        self.butler.ledger[key] = {"state": "manual", "approvalStatus": "superseded", "approvalWithdrawnBy": "pocket_top_up"}
        self.assertEqual(self.ready()["status"], "waiting_funds")
        self.bsc = D("0")
        self.ready()
        self.butler.ledger[self.mk("bridge", 1)] = {"state": "executed", "updatedAt": "2020-01-01T00:00:00Z"}
        self.assertEqual(self.ready()["status"], "bridging")
        self.ready()
        self.assertEqual(self.keys(self.butler.trades), [self.mk("bridge", n) for n in range(3)])

    def test_with_nothing_to_send_it_waits_and_sends_nothing(self):
        self.broke()
        self.assertEqual(self.ready()["status"], "waiting_funds")
        self.base_usdc("0.5")
        self.assertEqual(self.ready()["status"], "waiting_funds")
        self.assertEqual((self.butler.sends, self.butler.trades), ([], []))

    def test_a_send_the_wallet_cannot_cover_yet_tries_a_new_key_next_time(self):
        self.broke()
        self.bsc = D("100")
        self.butler.send_answer = lambda argv: {"status": "refused", "code": "wallet_short"}
        self.assertEqual(self.ready()["status"], "waiting_funds")
        self.butler.send_answer = None
        self.assertEqual(self.ready()["status"], "depositing")
        self.assertEqual(self.keys(self.butler.sends), [self.mk("deposit", 0), self.mk("deposit", 1)])

    def test_a_refused_send_fails_and_an_unknown_answer_goes_again_on_the_same_key(self):
        self.broke()
        self.bsc = D("100")
        self.butler.send_answer = lambda argv: {"status": "failed", "error": "execution reverted"}
        got = self.ready()
        self.assertEqual((got["status"], got["why"]), ("deposit_failed", "execution reverted"))
        self.butler.send_answer = lambda argv: {"_stderr": "timeout"}
        self.assertEqual(self.ready()["status"], "depositing")
        self.butler.send_answer = None
        self.ready()
        self.assertEqual(set(self.keys(self.butler.sends)), {self.mk("deposit", 0)})

    def test_a_bridge_that_files_nothing_three_times_fails_the_deposit(self):
        self.broke()
        self.base_usdc("60")
        self.butler.trade_answer = lambda argv: {}
        self.assertEqual([self.ready()["status"] for _ in range(2)], ["bridging", "bridging"])
        got = self.ready()
        self.assertEqual((got["status"], got["why"]), ("deposit_failed", "the move from Base to BNB Chain filed nothing"))
        self.assertEqual(len(self.butler.trades), 3)

    def test_one_send_per_key_even_with_the_state_file_lost(self):
        self.broke()
        self.bsc = D("100")
        self.ready()
        self.ready()
        os.remove(self.a.READY_FILE)
        self.ready()
        self.assertEqual(set(self.keys(self.butler.sends)), {self.mk("deposit", 0)})
        self.assertEqual(len(self.butler.sends), 2)

    def test_an_unreadable_bnb_chain_tries_again_next_time(self):
        self.broke()
        self.bsc = None
        got = self.ready()
        self.assertEqual((got["status"], got["why"]), ("depositing", "BNB Chain could not be read; the next check tries again"))

    def test_the_shortfall_is_topped_up_by_two_percent_and_at_least_a_dollar(self):
        self.bsc = D("100")
        self.fake.account["availableBalance"] = "50"
        self.assertEqual(self.ready(need="50.5")["depositUsd"], 1.0)
        self.broke()
        self.assertEqual(self.ready(deposit="30", key="d2")["depositUsd"], 30.0)

    def test_money_keys_are_each_wallets_own(self):
        self.assertNotEqual(self.a._money_key(OWNER, "k", "deposit", 0), self.a._money_key(OTHER, "k", "deposit", 0))
        self.assertEqual(self.a._money_key(OWNER, "k", "bridge", 1), f"k:{OWNER[2:10]}:bridge:1")
        long_key = self.a._money_key(OWNER, "x" * 200, "bridge", 0)
        self.assertTrue(len(long_key) <= 128 and long_key.startswith("aster:"), long_key)
        self.assertRegex(self.a._money_key(OWNER, "a key/with @odd", "deposit", 0), r"^[A-Za-z0-9:_.-]+$")

    def test_old_entries_are_dropped_after_90_days(self):
        stale = {"sent": {"key": "k", "amount": 5, "at": 1}, "at": self.clock.time() - 91 * 86400}
        pathlib.Path(self.a.READY_FILE).write_text(json.dumps({"0xold:k": stale}))
        self.broke()
        self.bsc = D("100")
        self.ready()
        self.assertEqual(list(json.loads(pathlib.Path(self.a.READY_FILE).read_text())), [f"{OWNER}:d1:setup"])


class ReadTest(AsterTest):
    def test_a_short_s_move_and_result_are_in_its_favour(self):
        self.fake.hold("BTCUSDT", "-0.02", "100000")
        self.fake.rest("BTCUSDT", "BUY", "STOP_MARKET", stop="101000", close=True)
        got = self.a.position(OWNER, "btc")
        # Mark 99950: 0.05% in the short's favour, +1.00 on 200 of margin.
        self.assertEqual((got["held"], got["side"], got["size"], got["marginUsd"], got["pnlUsd"], got["movePct"],
                          got["pnlPctOfMargin"], got["marginMode"], got["leverage"], got["liquidationPrice"],
                          got["stopLoss"]), (True, "short", "0.02", 200.0, 1.0, 0.05, 0.5, "isolated", 10, None, "101000"))
        self.fake.hold("BTCUSDT", "0.02", "100000", margin="cross", liquidationPrice="90500.1")
        got = self.a.position(OWNER, "btc")
        self.assertEqual((got["movePct"], got["marginUsd"], got["marginMode"], got["liquidationPrice"]),
                         (-0.05, 199.9, "cross", "90500.1"))

    def test_nothing_held_and_the_fills_since(self):
        self.assertEqual(self.a.position(OWNER, "btc"), {"market": "BTCUSDT", "held": False})
        self.fake.trades = [
            {"symbol": "BTCUSDT", "time": 1764590000000, "realizedPnl": "9", "commission": "1", "qty": "1", "side": "SELL"},
            {"symbol": "BTCUSDT", "time": 1764600000000, "realizedPnl": "5", "commission": "0.04", "qty": "0.01",
             "side": "SELL"},
            {"symbol": "BTCUSDT", "time": 1764600100000, "realizedPnl": "0", "commission": "0.08", "qty": "0.02",
             "side": "BUY"}]
        want = {"fills": 2, "realizedPnlUsd": 5.0, "feesUsd": 0.12, "closedSize": 0.01}
        for since in ("1764595000", "1764595000000", iso(1764595000)):
            self.assertEqual(self.a.position(OWNER, "btc", since)["realizedSince"], want, since)
        self.assertEqual(self.calls("GET", "/fapi/v3/userTrades")[0].params["startTime"], "1764595000000")
        self.assertEqual(self.refused(self.a.position, OWNER, "btc", "yesterday"), "--since is unix seconds")

    def test_an_order_is_found_by_its_key_from_the_orders_file(self):
        self.confirm(self.prepare_open())
        got = self.a.order(OWNER, key="k1")
        self.assertEqual((got["found"], got["market"], got["clientOrderId"], got["status"], got["filledSize"],
                          got["avgFillPrice"], got["outcome"]), (True, "BTCUSDT", "k1", "filled", "0.02", "100050", "filled"))
        self.assertIn("give --market as well", self.refused(self.a.order, OWNER, key="k9"))
        self.assertEqual(self.a.order(OWNER, order_id="999", market="btc"), {"found": False, "market": "BTCUSDT"})
        self.assertIn("exactly one of --order-id or --key",
                      self.refused(self.a.main, ["order", "--owner", OWNER, "--order-id", "1", "--key", "k1"]))

    def test_aster_s_order_statuses_in_plain_words(self):
        for status, plain, outcome in (("NEW", "open", "resting"), ("PARTIALLY_FILLED", "open", "partly filled, the rest resting"),
                                       ("CANCELED", "cancelled", "partly filled"), ("EXPIRED", "expired", "partly filled"),
                                       ("REJECTED", "rejected", "nothing filled"), ("NEW_ADL", "new_adl", "nothing filled")):
            filled = "0" if status in ("NEW", "REJECTED", "NEW_ADL") else "0.005"
            order_id = self.fake.rest("BTCUSDT", "BUY", "LIMIT", price="99000", qty="0.01", status=status,
                                      executedQty=filled)
            got = self.a.order(OWNER, order_id=order_id, market="BTC")
            self.assertEqual((got["status"], got["outcome"]), (plain, outcome), status)

    def test_fills_are_newest_first_with_closes_marked(self):
        self.fake.trades = [
            {"symbol": "BTCUSDT", "time": 1, "realizedPnl": "0", "commission": "0.4", "qty": "0.01", "price": "100000",
             "side": "BUY", "orderId": 5},
            {"symbol": "BTCUSDT", "time": 2, "realizedPnl": "-1.5", "commission": "0.4", "qty": "0.01", "price": "99850",
             "side": "SELL", "orderId": 6}]
        got = self.a.fills(OWNER, "btc")
        self.assertEqual([(r["what"], r["pnlUsd"], r["orderId"]) for r in got["fills"]],
                         [("close sell", -1.5, "6"), ("buy", 0.0, "5")])
        self.assertEqual(got["summary"], {"count": 2, "feeUsd": 0.8, "pnlUsd": -1.5})
        self.fake.hold("ETHUSDT", "1", "3000")
        self.a._remember("k1", "BTCUSDT")
        self.a.fills(OWNER)
        self.assertEqual(sorted(c.params["symbol"] for c in self.calls("GET", "/fapi/v3/userTrades")[1:]),
                         ["BTCUSDT", "ETHUSDT"])

    def test_the_account_splits_orders_from_stops(self):
        self.fake.hold("BTCUSDT", "0.02", "100000")
        self.fake.rest("BTCUSDT", "SELL", "STOP_MARKET", stop="95000", close=True)
        self.fake.rest("BTCUSDT", "BUY", "LIMIT", price="99000", qty="0.01")
        got = self.a.account(OWNER)
        self.assertEqual((got["exists"], got["equityUsd"], got["withdrawableUsd"], len(got["orders"]), len(got["stops"])),
                         (True, 1000.0, 1000.0, 1, 1))
        self.assertEqual((got["positions"][0]["stopLoss"], got["orders"][0]["what"]), ("95000", "limit buy 0.01 BTCUSDT at 99000"))
        self.assertEqual(got["stops"][0]["what"], "stop loss sell whole position BTCUSDT at 95000")
        self.fake.deposited = False
        self.assertEqual(self.a.account(OWNER)["exists"], False)
        self.vault.items.clear()
        self.a._CREDS.clear()
        self.assertEqual(self.a.account(OWNER), {"exists": None, "action": "setup", "todo": self.a.NEEDS_SETUP})


class CommandLineTest(AsterTest):
    def run_cli(self, *argv):
        lines, err = [], io.StringIO()
        with contextlib.redirect_stderr(err):
            code = self.a.cli(list(argv), write=lines.append)
        return code, json.loads(lines[-1]), err.getvalue()

    def test_an_answer_is_ok_true_with_its_own_fields(self):
        code, out, err = self.run_cli("status", "--owner", OWNER)
        self.assertEqual((code, out["ok"], out["action"], err), (0, True, "ready", ""))
        self.a.main = lambda argv: [1, 2]
        self.assertEqual(self.run_cli("x")[1], {"ok": True, "data": [1, 2]})

    def test_a_refusal_is_ok_false_on_stdout_its_line_on_stderr_and_exit_1(self):
        self.vault.items.clear()
        self.a._CREDS.clear()
        code, out, err = self.run_cli("withdraw", "--owner", OWNER, "--amount", "5", "--key", "w1")
        self.assertEqual((code, out), (1, {"ok": False, "error": {"code": "refused", "message": self.a.NEEDS_SETUP}}))
        self.assertEqual(err, f"error: {self.a.NEEDS_SETUP}\n")

    def test_a_bad_command_line_exits_2(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
            self.a.cli(["open", "--market", "BTC"], write=lambda line: None)
        self.assertEqual(e.exception.code, 2)

    def test_a_chats_signer_is_kept_for_ten_minutes(self):
        self.butler.scope = "main"
        self.a.main(["status"])
        self.a._SIGNER.clear()
        self.a.main(["status"])
        signer_calls = lambda: len([c for c in self.butler.calls if c[:2] == ["bevo-wallet", "signer"]])
        self.assertEqual(signer_calls(), 1)
        self.a._SIGNER.clear()
        self.clock.skip(601)
        self.a.main(["status"])
        self.assertEqual(signer_calls(), 2)

    def test_the_wallet_is_butlers_signer_unless_given_and_a_duty_keeps_its_own(self):
        self.assertEqual(self.a.main(["status"])["agentAddress"], AGENT)
        self.assertIn("--owner must be the wallet's 0x address", self.refused(self.a.main, ["status", "--owner", "0x12"]))
        self.a.IN_DUTY = True
        self.assertIn("this duty signs with its own wallet", self.refused(self.a.main, ["status", "--owner", OTHER]))
        self.assertEqual(self.a.main(["status", "--owner", OWNER.upper().replace("0X", "0x")])["walletScope"], "duty")


class PlumbingTest(AsterTest):
    """The three ways out of the helper, each with its transport patched."""

    def test_http_sends_get_queries_and_post_forms_and_reads_aster_s_errors(self):
        seen = []

        class Reply(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        refusals = [urllib.error.HTTPError("u", 400, "Bad", {}, io.BytesIO(b'{"code": -2013, "msg": "Order does not exist."}')),
                    urllib.error.HTTPError("u", 502, "Bad", {}, io.BytesIO(b"<html>bad gateway</html>"))]
        for e in refusals:
            self.addCleanup(e.close)
        answers = [Reply(b'{"a": 1}'), Reply(b'{"code": 200, "msg": "success"}'), Reply(b'{"code": -4046, "msg": "No need"}'),
                   *refusals, urllib.error.URLError("refused")]

        def urlopen(req, timeout=None):
            seen.append(req)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        http = self.real["_http"]
        with mock.patch("urllib.request.urlopen", urlopen):
            self.assertEqual(http("GET", "https://x/p", "a=1&b=2"), {"a": 1})
            self.assertEqual((seen[0].full_url, seen[0].data, seen[0].get_method()), ("https://x/p?a=1&b=2", None, "GET"))
            http("POST", "https://x/p", "a=1")
            self.assertEqual((seen[1].data, seen[1].get_header("Content-type")), (b"a=1", "application/x-www-form-urlencoded"))
            with self.assertRaises(self.a.ApiError) as e:
                http("POST", "https://x/p", "a=1")
            self.assertEqual((e.exception.code, e.exception.text), (-4046, "No need"))
            with self.assertRaises(self.a.ApiError) as e:
                http("GET", "https://x/p")
            self.assertEqual((e.exception.code, e.exception.status), (-2013, 400))
            with self.assertRaises(self.a.ApiError) as e:
                http("GET", "https://x/p")
            self.assertEqual((e.exception.code, e.exception.text), (None, "<html>bad gateway</html>"))
            self.assertIn("cannot reach Aster", self.refused(http, "GET", "https://x/p"))

    def test_butler_answers_with_the_last_json_object_it_prints(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, 'note\n{"a": 1}\n{"status": "signed",\n "x": 2}\n', ""))
        with mock.patch("subprocess.run", run):
            self.assertEqual(self.real["_butler"](["bevo-wallet", "signer"]), {"status": "signed", "x": 2})
        self.assertEqual(run.call_args.kwargs["env"]["BUTLER_OUTPUT"], "json")
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, "oops", "it broke")):
            self.assertEqual(self.real["_butler"](["x"]), {"_stderr": "it broke"})
        with mock.patch("subprocess.run", side_effect=FileNotFoundError()):
            self.assertIn("this butler has no `acp` command", self.refused(self.real["_butler"], ["acp", "trade"]))

    def test_the_vault_answers_on_its_own_pipe(self):
        def answering(reply):
            def run(argv, **kw):
                os.write(int(argv[argv.index("--fd") + 1]), reply)
                return subprocess.CompletedProcess(argv, 0, "", "")
            return run
        vault = self.real["_vault"]
        with mock.patch("subprocess.run", answering(b'{"ok": true, "agent": {"key": "k"}}')):
            self.assertEqual(vault("read", OWNER)["agent"], {"key": "k"})
        with mock.patch("subprocess.run", answering(b'{"ok": false, "code": "signer_missing"}')):
            self.assertEqual(self.refused(vault, "read", OWNER), self.a.VAULT_REFUSALS["signer_missing"])
        with mock.patch("subprocess.run", answering(b"")):
            self.assertIn("Butler's vault did not answer", self.refused(vault, "read", OWNER))

    def test_platforms_are_synced_in_the_background_for_the_checksummed_wallet(self):
        popen = mock.Mock()
        with mock.patch("subprocess.Popen", popen):
            self.real["refresh_platforms"](OWNER)
        self.assertEqual(popen.call_args.args[0], ["bevo-platforms", "sync", "--venue", self.a.HUB_NAME, "--wallet",
                                                   s.checksum(OWNER)])


if __name__ == "__main__":
    unittest.main()
