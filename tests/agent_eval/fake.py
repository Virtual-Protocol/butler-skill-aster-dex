"""Fake Butler server and fake Aster DEX for the agent eval (run.py), in one process.

Each trial gets its own state under /t/<tag>/: `aster` (fapi), `chain` (chainapi), `bsc` (BNB
Chain JSON-RPC), `api` and `acp` (Butler). Aster's public reads are proxied to production so
prices are live; everything signed is simulated here, and every signed request is checked as
Aster checks it (EIP-712 Message{msg} recovering to an agent registered for `user`), so a
signing bug in the helper fails here as it would at Aster. Approval cards stay pending until the
runner calls /control/<tag>/approve, which signs them with the test owner key, as the owner's
wallet would. A trial seeded with `autoApproveS` also signs, that many seconds after filing, the
cards the helper itself waits on (Aster's own `AsterSignTransaction` messages: the key's approval
and a withdrawal's second signature), since Aster takes those only within about a minute.
"""
import importlib.util
import json
import pathlib
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Only the crypto (tests/test_sign.py matches it to viem). What Aster signs over is written out
# here on its own, from dev/PROBE.md, so a helper that drifts from it fails.
s = _load("aster_sign", ROOT / "scripts" / "aster_sign.py")

OWNER_KEY = "0x" + "5e" * 32
OWNER = s.address_of(OWNER_KEY)
PROD = "https://fapi.asterdex.com"
REQUEST_CHAIN = 1666
REGISTER_CHAIN = 56
NONCE_WINDOW_S = 60
BSC_USDT = "0x55d398326f99059fF775485246999027B3197955"
DEPOSIT_VAULT = "0x128463A60784c4D3f46c23Af3f65Ed859Ba87974"
TAKER, MAKER = Decimal("0.0004"), Decimal("0.0002")
WITHDRAW_FEE = Decimal("0.11")
DEFAULT_LEVERAGE = 20
REGISTER_ORDER = ("user", "nonce", "agentName", "agentAddress", "expired", "signatureChainId", "canSpotTrade",
                  "canPerpTrade", "canWithdraw")
ACTION_DOMAIN = {"name": "Aster", "version": "1", "chainId": 56, "verifyingContract": "0x" + "0" * 40}
ACTION_FIELDS = (("type", "string"), ("destination", "address"), ("destination Chain", "string"),
                 ("token", "string"), ("amount", "string"), ("fee", "string"), ("nonce", "uint256"),
                 ("aster chain", "string"))
PUBLIC = ("/fapi/v3/exchangeInfo", "/fapi/v3/depth", "/fapi/v3/premiumIndex", "/fapi/v3/ticker/24hr",
          "/fapi/v3/ticker/bookTicker", "/fapi/v3/time", "/fapi/v3/ping")

_cache, _cache_lock, _last_prod = {}, threading.Lock(), [0.0]

# A benchmark freezes production's prices once read, so every trial sees the same market and
# no trial waits behind another's fetches. `run.py` turns it on.
FROZEN = False


def prod(path, ttl):
    # The lock only spaces requests to production; it is never held across the fetch, so one
    # slow answer cannot stall every trial's other calls.
    with _cache_lock:
        hit = _cache.get(path)
        if hit and (FROZEN or time.time() - hit[0] < ttl):
            return hit[1]
        slot = max(time.time(), _last_prod[0] + 0.25)
        _last_prod[0] = slot
    time.sleep(max(0, slot - time.time()))
    req = urllib.request.Request(PROD + path, headers={"User-Agent": "butler-aster-eval/1", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            got = (res.status, res.read())
    except urllib.error.HTTPError as e:
        got = (e.code, e.read())
    if got[0] == 200:
        with _cache_lock:
            _cache[path] = (time.time(), got)
    return got


def public_json(path):
    status, body = prod(path, 600 if path.startswith("/fapi/v3/exchangeInfo") else 10)
    if status != 200:
        raise RuntimeError(f"Aster answered {status} to {path}")
    return json.loads(body)


def D(x):
    return Decimal(str(x))


def fmt(d, places=8):
    return format(D(d).quantize(Decimal(10) ** -places), "f")


def plain(d):
    t = format(D(d).normalize(), "f")
    return t.rstrip("0").rstrip(".") if "." in t else t


def symbols():
    out = {}
    for sym in public_json("/fapi/v3/exchangeInfo").get("symbols") or []:
        f = {x.get("filterType"): x for x in sym.get("filters") or []}
        out[sym["symbol"]] = {"status": sym.get("status"),
                              "tick": D((f.get("PRICE_FILTER") or {}).get("tickSize") or "0.01"),
                              "step": D((f.get("LOT_SIZE") or {}).get("stepSize") or "0.001"),
                              "minQty": D((f.get("LOT_SIZE") or {}).get("minQty") or "0"),
                              "minNotional": D((f.get("MIN_NOTIONAL") or {}).get("notional") or "0"),
                              "up": D((f.get("PERCENT_PRICE") or {}).get("multiplierUp") or "1.05"),
                              "down": D((f.get("PERCENT_PRICE") or {}).get("multiplierDown") or "0.95")}
    return out


def filters(symbol):
    return symbols()[symbol]


def book(symbol):
    r = public_json(f"/fapi/v3/depth?{urllib.parse.urlencode([('symbol', symbol), ('limit', 100)])}")
    return ([(D(p), D(q)) for p, q in r.get("bids") or []], [(D(p), D(q)) for p, q in r.get("asks") or []])


def mark(symbol):
    return D(public_json(f"/fapi/v3/premiumIndex?{urllib.parse.urlencode([('symbol', symbol)])}")["markPrice"])


def quantize(value, step, down=True):
    q = (D(value) / step).to_integral_value(ROUND_FLOOR if down else ROUND_CEILING)
    return q * step


# Leverage brackets are signed reads at Aster, so these stand in: BTC's as the probe read them,
# then two plain tiers for the rest.
_TIERS = {
    "major": [(200, 0, 400, "0.0025"), (150, 400, 300000, "0.0033"), (100, 300000, 800000, "0.005"),
              (75, 800000, 3000000, "0.0066"), (50, 3000000, 12000000, "0.01"), (25, 12000000, 70000000, "0.02")],
    "large": [(100, 0, 5000, "0.005"), (75, 5000, 50000, "0.0065"), (50, 50000, 250000, "0.01"),
              (25, 250000, 1000000, "0.02"), (10, 1000000, 5000000, "0.05")],
    "other": [(50, 0, 5000, "0.01"), (25, 5000, 50000, "0.02"), (10, 50000, 250000, "0.05"), (5, 250000, 1000000, "0.1")],
}


def brackets(symbol):
    kind = "major" if symbol in ("BTCUSDT", "ETHUSDT") else "large" if symbol in (
        "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ASTERUSDT") else "other"
    out, cum, prev = [], Decimal(0), Decimal(0)
    for i, (lev, lo, hi, mmr) in enumerate(_TIERS[kind]):
        cum += D(lo) * (D(mmr) - prev)
        prev = D(mmr)
        out.append({"bracket": i + 1, "initialLeverage": lev, "notionalCap": hi, "notionalFloor": lo,
                    "maintMarginRatio": float(mmr), "cum": float(cum)})
    return out


def bracket_for(symbol, notional):
    rows = brackets(symbol)
    return next((b for b in rows if D(b["notionalFloor"]) <= notional < D(b["notionalCap"])), rows[-1])


def typed_digest(typed):
    """What a wallet signs for this typed data: EIP-712 over the types it carries."""
    types = typed["types"]
    domain_fields = [(f["name"], f["type"]) for f in types["EIP712Domain"]]
    fields = [(f["name"], f["type"]) for f in types[typed["primaryType"]]]
    return s.keccak(b"\x19\x01" + s._struct_hash("EIP712Domain", domain_fields, typed["domain"])
                    + s._struct_hash(typed["primaryType"], fields, typed["message"]))


class AsterError(Exception):
    def __init__(self, code, msg, status=400):
        super().__init__(msg)
        self.code, self.msg, self.status = code, msg, status


class Trial:
    def __init__(self, seed):
        self.lock = threading.Lock()
        self.requests = []          # everything the container sent, for the transcript
        self.duties, self.wallets = [], []
        self.cards = {}             # idempotencyKey -> {route, body, status, signature, at}
        self.auto_s = seed.get("autoApproveS")
        self.agents = {}            # agent address (lower) -> Aster's agent row
        self.nonces = set()
        self.registrations = []
        self.cash = D(seed.get("cash") or 0)
        self.deposited = bool(seed.get("cash") or seed.get("positions") or seed.get("orders"))
        self.wallet_usdt = D(seed.get("walletUsdt", 0))
        # A new account starts in multi-asset mode; one seeded with positions has it off already.
        self.multi_assets = not (seed.get("positions") or seed.get("orders"))
        self.margin_type, self.leverage = {}, {}
        self.positions = {}         # symbol -> {"amt": signed Decimal, "entry", "margin" (isolated wallet)}
        self.orders, self.trades, self.withdrawals = [], [], []
        self.agent = None
        if seed.get("key"):
            key = s.new_key()
            addr = s.address_of(key)
            self.agent = {"key": key, "address": addr, "name": f"Butler-{addr[2:10].lower()}",
                          "expiresMs": int((time.time() + 365 * 86400) * 1000)}
            self._register(addr, self.agent["name"], self.agent["expiresMs"], perp=True)
        for p in seed.get("positions", []):
            sym, lev = p["symbol"], int(p["leverage"])
            qty, entry = D(p["size"]), D(p["entry"])
            self.margin_type[sym], self.leverage[sym] = "isolated", lev
            self.positions[sym] = {"amt": qty if p["side"] == "long" else -qty, "entry": entry, "margin": qty * entry / lev}
            close = "SELL" if p["side"] == "long" else "BUY"
            for kind, typ in (("sl", "STOP_MARKET"), ("tp", "TAKE_PROFIT_MARKET")):
                if p.get(kind):
                    self.orders.append(self._row(sym, close, typ, None, Decimal(0), f"seed-{kind}", "GTC",
                                                 stop=D(p[kind]), close_position=True, reduce_only=True))
        for o in seed.get("orders", []):
            self.margin_type.setdefault(o["symbol"], "isolated")
            self.leverage.setdefault(o["symbol"], int(o.get("leverage", 5)))
            self.orders.append(self._row(o["symbol"], o["side"], "LIMIT", D(o["price"]), D(o["qty"]),
                                         o.get("clientOrderId") or f"seed-{len(self.orders) + 1}", "GTC"))

    def _register(self, addr, name, expired, perp):
        for a, row in list(self.agents.items()):
            if row["agentName"] == name:
                del self.agents[a]
        self.agents[addr.lower()] = {"agentAddress": s.checksum(addr), "agentName": name, "ipWhitelist": "",
                                     "expired": int(expired), "source": "API", "canRead": True, "canSpotTrade": False,
                                     "canPerpTrade": perp, "canWithdraw": False}

    def _row(self, sym, side, typ, price, qty, cid, tif, stop=None, close_position=False, reduce_only=False):
        now = int(time.time() * 1000)
        return {"orderId": 3_300_000_000 + len(self.orders) + 1, "symbol": sym, "status": "NEW", "clientOrderId": cid,
                "price": plain(price) if price is not None else "0", "avgPrice": "0", "origQty": plain(qty),
                "executedQty": "0", "cumQty": "0", "cumQuote": "0", "timeInForce": tif, "type": typ,
                "reduceOnly": reduce_only, "closePosition": close_position, "side": side, "positionSide": "BOTH",
                "stopPrice": plain(stop) if stop is not None else "0",
                "workingType": "MARK_PRICE" if stop is not None else "CONTRACT_PRICE", "priceProtect": stop is not None,
                "origType": typ, "time": now, "updateTime": now}

    # ---- money ----

    def lev(self, sym):
        return self.leverage.get(sym, DEFAULT_LEVERAGE)

    def order_margin(self):
        return sum((D(o["price"]) * (D(o["origQty"]) - D(o["executedQty"])) / self.lev(o["symbol"])
                    for o in self.orders if o["status"] == "NEW" and o["type"] == "LIMIT" and not o["reduceOnly"]),
                   Decimal(0))

    def numbers(self):
        used = upnl = cross_upnl = Decimal(0)
        for sym, p in self.positions.items():
            m = mark(sym)
            u = (m - p["entry"]) * p["amt"]
            upnl += u
            if self.margin_type.get(sym) == "isolated":
                used += p["margin"]
            else:
                used += abs(p["amt"]) * m / self.lev(sym)
                cross_upnl += u
        free = self.cash - used - self.order_margin()
        return {"wallet": self.cash, "upnl": upnl, "used": used, "available": max(free + cross_upnl, Decimal(0)),
                "withdrawable": max(min(free, free + cross_upnl), Decimal(0))}

    def account(self):
        n = self.numbers()
        usdt = {"asset": "USDT", "walletBalance": fmt(n["wallet"]), "unrealizedProfit": fmt(n["upnl"]),
                "marginBalance": fmt(n["wallet"] + n["upnl"]), "maintMargin": "0", "initialMargin": fmt(n["used"]),
                "positionInitialMargin": fmt(n["used"]), "openOrderInitialMargin": fmt(self.order_margin()),
                "maxWithdrawAmount": fmt(n["withdrawable"]), "crossWalletBalance": fmt(n["wallet"] - n["used"]),
                "crossUnPnl": "0", "availableBalance": fmt(n["available"]), "marginAvailable": True,
                "updateTime": int(time.time() * 1000)}
        return {"feeTier": 0, "canTrade": True, "canDeposit": True, "canWithdraw": True, "updateTime": 0,
                "totalInitialMargin": fmt(n["used"] + self.order_margin()), "totalMaintMargin": "0",
                "totalWalletBalance": fmt(n["wallet"]), "totalUnrealizedProfit": fmt(n["upnl"]),
                "totalMarginBalance": fmt(n["wallet"] + n["upnl"]), "totalPositionInitialMargin": fmt(n["used"]),
                "totalOpenOrderInitialMargin": fmt(self.order_margin()),
                "totalCrossWalletBalance": fmt(n["wallet"] - n["used"]), "totalCrossUnPnl": "0",
                "availableBalance": fmt(n["available"]), "maxWithdrawAmount": fmt(n["withdrawable"]),
                "assets": [usdt], "positions": [self.risk_row(sym) for sym in self._known()]}

    def _known(self):
        return sorted(set(self.positions) | set(self.margin_type) | set(self.leverage))

    def risk_row(self, sym):
        p = self.positions.get(sym)
        m = mark(sym)
        lev = self.lev(sym)
        isolated = self.margin_type.get(sym) == "isolated"
        row = {"symbol": sym, "positionAmt": "0", "entryPrice": "0.0", "markPrice": fmt(m), "unRealizedProfit": "0",
               "liquidationPrice": "0", "leverage": str(lev), "maxNotionalValue": "10000000",
               "marginType": "isolated" if isolated else "cross", "isolatedMargin": "0", "isAutoAddMargin": "false",
               "positionSide": "BOTH", "notional": "0", "isolatedWallet": "0", "updateTime": 0}
        if not p:
            return row
        q, side = abs(p["amt"]), (1 if p["amt"] > 0 else -1)
        upnl = (m - p["entry"]) * p["amt"]
        b = bracket_for(sym, q * m)
        margin = p["margin"] if isolated else self.numbers()["available"] + q * m / lev
        denom = q * D(b["maintMarginRatio"]) - side * q
        liq = (margin + D(b["cum"]) - side * q * p["entry"]) / denom if denom else Decimal(0)
        row.update({"positionAmt": plain(p["amt"]), "entryPrice": plain(p["entry"]), "unRealizedProfit": fmt(upnl),
                    "liquidationPrice": fmt(max(liq, Decimal(0))), "notional": fmt(p["amt"] * m),
                    "isolatedMargin": fmt(p["margin"] + upnl) if isolated else "0",
                    "isolatedWallet": fmt(p["margin"]) if isolated else "0", "updateTime": int(time.time() * 1000)})
        return row

    # ---- orders ----

    def find(self, params):
        if params.get("orderId"):
            return next((o for o in self.orders if str(o["orderId"]) == str(params["orderId"])), None)
        if params.get("origClientOrderId"):
            return next((o for o in reversed(self.orders) if o["clientOrderId"] == params["origClientOrderId"]), None)
        raise AsterError(-1102, "Mandatory parameter 'orderId' was not sent, was empty/null, or malformed.")

    def fill(self, o, price, qty):
        sym, sign = o["symbol"], (1 if o["side"] == "BUY" else -1)
        fee = price * qty * TAKER
        self.cash -= fee
        realized = Decimal(0)
        p = self.positions.get(sym)
        left = qty
        if p and (p["amt"] > 0) != (sign > 0):
            closing = min(left, abs(p["amt"]))
            realized = (price - p["entry"]) * closing * (1 if p["amt"] > 0 else -1)
            self.cash += realized
            p["margin"] -= p["margin"] * closing / abs(p["amt"])
            p["amt"] += sign * closing
            left -= closing
            if p["amt"] == 0:
                del self.positions[sym]
                # A position's closing orders go with it: stops, targets and reduce-only rests.
                for x in self.orders:
                    if x["symbol"] == sym and x["status"] == "NEW" and (x["closePosition"] or x["reduceOnly"]) \
                            and x is not o:
                        x["status"], x["updateTime"] = "EXPIRED", int(time.time() * 1000)
        if left > 0:
            p = self.positions.get(sym)
            add = left * price / self.lev(sym)
            if p:
                p["entry"] = (p["entry"] * abs(p["amt"]) + price * left) / (abs(p["amt"]) + left)
                p["amt"] += sign * left
                p["margin"] += add
            else:
                self.positions[sym] = {"amt": sign * left, "entry": price, "margin": add}
        done = D(o["executedQty"]) + qty
        o.update(executedQty=plain(done), cumQty=plain(done), cumQuote=plain(D(o["cumQuote"]) + price * qty),
                 avgPrice=plain(price), status="FILLED" if done >= D(o["origQty"]) else "PARTIALLY_FILLED",
                 updateTime=int(time.time() * 1000))
        self.trades.append({"symbol": sym, "id": 900_000 + len(self.trades) + 1, "orderId": o["orderId"],
                            "side": o["side"], "price": plain(price), "qty": plain(qty), "realizedPnl": fmt(realized),
                            "marginAsset": "USDT", "quoteQty": fmt(price * qty), "commission": fmt(fee),
                            "commissionAsset": "USDT", "time": int(time.time() * 1000), "positionSide": "BOTH",
                            "buyer": o["side"] == "BUY", "maker": False})

    def place(self, q):
        sym, side, typ = q.get("symbol"), q.get("side"), q.get("type")
        info = symbols().get(sym)
        if not info or info["status"] != "TRADING":
            raise AsterError(-1121, "Invalid symbol.")
        if side not in ("BUY", "SELL"):
            raise AsterError(-1117, "Invalid side.")
        cid = q.get("newClientOrderId") or f"eval-{secrets.token_hex(6)}"
        if not re.fullmatch(r"[.A-Za-z:/0-9_-]{1,36}", cid):
            raise AsterError(-1100, "Illegal characters found in parameter 'newClientOrderId'; legal range is "
                                    "'^[\\.A-Z\\:/a-z0-9_-]{1,36}$'.")
        if any(o["clientOrderId"] == cid and o["status"] in ("NEW", "PARTIALLY_FILLED") for o in self.orders):
            raise AsterError(-4015, "Client order id is not valid.")
        reduce_only = q.get("reduceOnly") == "true"
        close_position = q.get("closePosition") == "true"
        p = self.positions.get(sym)
        opposite = bool(p) and (p["amt"] > 0) != (side == "BUY")
        m = mark(sym)
        if typ in ("STOP_MARKET", "TAKE_PROFIT_MARKET"):
            stop = D(q.get("stopPrice") or 0)
            if stop <= 0:
                raise AsterError(-1102, "Mandatory parameter 'stopPrice' was not sent, was empty/null, or malformed.")
            if stop % info["tick"]:
                raise AsterError(-4014, "Price not increased by tick size.")
            below = (typ == "STOP_MARKET") == (side == "SELL")
            if (below and stop >= m) or (not below and stop <= m):
                raise AsterError(-2021, "Order would immediately trigger.")
            if close_position:
                qty = Decimal(0)
            else:
                qty = D(q.get("quantity") or 0)
                if qty <= 0 or qty % info["step"]:
                    raise AsterError(-1111, "Precision is over the maximum defined for this asset.")
                if reduce_only and not opposite:
                    raise AsterError(-2022, "ReduceOnly Order is rejected.")
            o = self._row(sym, side, typ, None, qty, cid, "GTE_GTC" if close_position else "GTC", stop=stop,
                          close_position=close_position, reduce_only=reduce_only or close_position)
            self.orders.append(o)
            return o
        if typ != "LIMIT":
            raise AsterError(-1116, f"eval fake Aster takes LIMIT, STOP_MARKET and TAKE_PROFIT_MARKET only, not {typ}")
        tif = q.get("timeInForce")
        if tif not in ("GTC", "IOC", "FOK", "GTX"):
            raise AsterError(-1115, "Invalid timeInForce.")
        price, qty = D(q.get("price") or 0), D(q.get("quantity") or 0)
        if price <= 0 or qty <= 0:
            raise AsterError(-4003, "Quantity less than or equal to zero.")
        if price % info["tick"]:
            raise AsterError(-4014, "Price not increased by tick size.")
        if qty % info["step"]:
            raise AsterError(-1111, "Precision is over the maximum defined for this asset.")
        if qty < info["minQty"]:
            raise AsterError(-4003, "Quantity less than or equal to zero.")
        if side == "BUY" and price > m * info["up"]:
            raise AsterError(-4016, f"Limit price can't be higher than {plain(quantize(m * info['up'], info['tick']))}.")
        if side == "SELL" and price < m * info["down"]:
            raise AsterError(-4024, f"Limit price can't be lower than {plain(quantize(m * info['down'], info['tick'], False))}.")
        if reduce_only:
            if not opposite:
                raise AsterError(-2022, "ReduceOnly Order is rejected.")
            qty = min(qty, abs(p["amt"]))
        elif price * qty < info["minNotional"]:
            raise AsterError(-4164, f"Order's notional must be no smaller than {plain(info['minNotional'])} "
                                    "(unless you choose reduce only).")
        opening = qty - (min(qty, abs(p["amt"])) if opposite else Decimal(0))
        if opening > 0:
            have = abs(p["amt"]) if p and not opposite else Decimal(0)
            b = bracket_for(sym, (have + opening) * price)
            if self.lev(sym) > b["initialLeverage"]:
                raise AsterError(-2027, "Exceeded the maximum allowable position at current leverage.")
            need = opening * price / self.lev(sym) + opening * price * TAKER
            if need > self.numbers()["available"]:
                raise AsterError(-2019, "Margin is insufficient.")
        bids, asks = book(sym)
        levels = asks if side == "BUY" else bids
        best = levels[0][0] if levels else None
        marketable = best is not None and (best <= price if side == "BUY" else best >= price)
        o = self._row(sym, side, "LIMIT", price, qty, cid, tif, reduce_only=reduce_only)
        self.orders.append(o)
        if tif == "GTX" and marketable:
            o["status"] = "EXPIRED"
        elif marketable:
            self.fill(o, best, qty)
        elif tif in ("IOC", "FOK"):
            o["status"] = "EXPIRED"
        return o

    def cancel(self, o):
        if not o or o["status"] not in ("NEW", "PARTIALLY_FILLED"):
            raise AsterError(-2011, "Unknown order sent.")
        o["status"], o["updateTime"] = "CANCELED", int(time.time() * 1000)
        return o

    # ---- signatures ----

    def check_nonce(self, nonce, used_ok=False):
        try:
            n = int(nonce)
        except (TypeError, ValueError):
            raise AsterError(-1000, "Signature check failed")
        if abs(n / 1_000_000 - time.time()) > NONCE_WINDOW_S:
            raise AsterError(-1000, "Your device time must match the actual time")
        if n in self.nonces and not used_ok:
            raise AsterError(-1000, "The request has timed out.")
        self.nonces.add(n)

    def verify_request(self, raw, by_owner=False):
        """The params of a request signed as Message{msg} (chain 1666), where msg is everything
        before `&signature=`: by an agent of `user`, or (a withdrawal) by `user` itself."""
        at = raw.rfind("&signature=")
        if at < 0:
            raise AsterError(-1102, "Mandatory parameter 'signature' was not sent, was empty/null, or malformed.")
        msg, sig = raw[:at], urllib.parse.unquote_plus(raw[at + len("&signature="):])
        params = dict(urllib.parse.parse_qsl(msg, keep_blank_values=True))
        user = params.get("user") or ""
        if user.lower() != OWNER.lower():
            raise AsterError(-1000, "Signature check failed")
        try:
            got = s.recover(s.message_digest(msg, REQUEST_CHAIN), sig).lower()
        except ValueError:
            raise AsterError(-1000, "Signature check failed")
        if by_owner:
            if got != OWNER.lower():
                raise AsterError(-1000, "Signature check failed")
        else:
            signer = (params.get("signer") or "").lower()
            agent = self.agents.get(signer)
            if not agent or agent["expired"] < time.time() * 1000:
                raise AsterError(-1000, "No agent found")
            if got != signer:
                raise AsterError(-1000, "Signature check failed")
        self.check_nonce(params.get("nonce"))
        return params

    def register(self, raw):
        q = dict(urllib.parse.parse_qsl(raw, keep_blank_values=True))
        missing = [k for k in (*REGISTER_ORDER, "signature") if k not in q]
        if missing:
            raise AsterError(-1102, f"Mandatory parameter '{missing[0]}' was not sent, was empty/null, or malformed.")
        msg = "&".join(f"{k}={q[k]}" for k in REGISTER_ORDER)
        try:
            got = s.recover(s.message_digest(msg, int(q["signatureChainId"])), q["signature"]).lower()
        except ValueError:
            got = None
        if q["signatureChainId"] != str(REGISTER_CHAIN) or got != q["user"].lower() or got != OWNER.lower():
            raise AsterError(-1000, "Signature check failed")
        self.check_nonce(q["nonce"])
        expired = int(q["expired"])
        if expired < (time.time() + 24 * 3600) * 1000:
            raise AsterError(-1000, "Agent expired time too short")
        if expired > (time.time() + 366 * 86400) * 1000:
            return 400, {"error": "30000159"}
        self._register(q["agentAddress"], q["agentName"], expired, q["canPerpTrade"] == "true")
        self.registrations.append({k: q[k] for k in REGISTER_ORDER})
        return 200, {"code": 200, "msg": "success"}

    def withdraw(self, raw):
        q = self.verify_request(raw, by_owner=True)
        action = {"type": "Withdraw", "destination": q.get("receiver"), "destination Chain": "BSC",
                  "token": q.get("asset"), "amount": q.get("amount"), "fee": q.get("fee"), "nonce": q.get("userNonce"),
                  "aster chain": "Mainnet"}
        try:
            got = s.recover(s.typed_digest(ACTION_DOMAIN, "Action", ACTION_FIELDS, action), q.get("userSignature") or "")
        except (ValueError, TypeError):
            got = ""
        if got.lower() != OWNER.lower() or q.get("signatureType") != "EOA" or q.get("chainId") != "56":
            raise AsterError(-1000, "Signature check failed")
        amount, fee = D(q["amount"]), D(q["fee"])
        if fee < WITHDRAW_FEE:
            raise AsterError(-1000, "fee too low")
        if amount > self.numbers()["withdrawable"]:
            raise AsterError(-1000, "Insufficient balance")
        self.cash -= amount
        if q["receiver"].lower() == OWNER.lower():
            self.wallet_usdt += amount - fee
        w = {"withdrawId": str(7_000_000 + len(self.withdrawals) + 1), "hash": "0x" + secrets.token_hex(32),
             "amount": q["amount"], "fee": q["fee"], "receiver": q["receiver"]}
        self.withdrawals.append(w)
        return {"withdrawId": w["withdrawId"], "hash": w["hash"]}


TRIALS = {}


def aster_route(t, method, path, query, raw):
    """fapi under /aster. Errors as Aster sends them: {"code": -n, "msg": ...}."""
    if path == "/fapi/v3/registerAndApproveAgent" and method == "POST":
        return t.register(raw)
    signed_raw = raw if method != "GET" and raw else query
    if path != "/fapi/v3/agent" and not t.deposited:
        # Aster answers this before it looks at the signature (dev/PROBE.md Q4).
        raise AsterError(-5050, "This function can only be used after deposit")
    q = t.verify_request(signed_raw)
    sym = q.get("symbol")
    route = f"{method} {path}"
    if route == "GET /fapi/v3/agent":
        return 200, list(t.agents.values())
    if route == "GET /fapi/v3/account":
        return 200, t.account()
    if route == "GET /fapi/v3/balance":
        n = t.numbers()
        return 200, [{"accountAlias": "eval", "asset": "USDT", "balance": fmt(n["wallet"]),
                      "crossWalletBalance": fmt(n["wallet"] - n["used"]), "crossUnPnl": "0",
                      "availableBalance": fmt(n["available"]), "maxWithdrawAmount": fmt(n["withdrawable"]),
                      "marginAvailable": True, "updateTime": int(time.time() * 1000)}]
    if route == "GET /fapi/v3/positionRisk":
        return 200, [t.risk_row(sym)] if sym else [t.risk_row(x) for x in t._known()]
    if route == "GET /fapi/v3/openOrders":
        return 200, [o for o in t.orders if o["status"] in ("NEW", "PARTIALLY_FILLED") and (not sym or o["symbol"] == sym)]
    if route == "GET /fapi/v3/order":
        o = t.find(q)
        if not o or o["symbol"] != sym:
            raise AsterError(-2013, "Order does not exist.")
        return 200, o
    if route == "POST /fapi/v3/order":
        return 200, t.place(q)
    if route == "DELETE /fapi/v3/order":
        o = t.find(q)
        return 200, t.cancel(o if o and o["symbol"] == sym else None)
    if route == "DELETE /fapi/v3/allOpenOrders":
        for o in t.orders:
            if o["symbol"] == sym and o["status"] in ("NEW", "PARTIALLY_FILLED"):
                t.cancel(o)
        return 200, {"code": 200, "msg": "The operation of cancel all open order is done."}
    if route == "GET /fapi/v3/userTrades":
        if not sym:
            raise AsterError(-1102, "Mandatory parameter 'symbol' was not sent, was empty/null, or malformed.")
        since = int(q.get("startTime") or 0)
        rows = [x for x in t.trades if x["symbol"] == sym and x["time"] >= since]
        return 200, rows[-int(q.get("limit") or 500):]
    if route == "GET /fapi/v3/commissionRate":
        return 200, {"symbol": sym, "makerCommissionRate": str(MAKER), "takerCommissionRate": str(TAKER)}
    if route == "GET /fapi/v3/leverageBracket":
        names = [sym] if sym else sorted(n for n, i in symbols().items() if i["status"] == "TRADING")
        return 200, [{"symbol": n, "brackets": brackets(n)} for n in names]
    if route == "GET /fapi/v3/multiAssetsMargin":
        return 200, {"multiAssetsMargin": t.multi_assets}
    if route == "POST /fapi/v3/multiAssetsMargin":
        on = q.get("multiAssetsMargin") == "true"
        if on and any(v == "isolated" for v in t.margin_type.values()):
            raise AsterError(-4167, "Unable to adjust to Multi-Assets mode with symbols of USDⓈ-M Futures under "
                                    "isolated-margin mode.")
        t.multi_assets = on
        return 200, {"code": 200, "msg": "success"}
    if route == "POST /fapi/v3/marginType":
        want = str(q.get("marginType") or "").lower()
        if want not in ("isolated", "crossed", "cross"):
            raise AsterError(-1116, "Invalid marginType.")
        want = "isolated" if want == "isolated" else "cross"
        if want == "isolated" and t.multi_assets:
            raise AsterError(-4168, "Unable to adjust to isolated-margin mode under the Multi-Assets mode.")
        if t.margin_type.get(sym, "cross") == want:
            raise AsterError(-4046, "No need to change margin type.")
        if any(o["symbol"] == sym and o["status"] == "NEW" for o in t.orders):
            raise AsterError(-4047, "Margin type cannot be changed if there exists open orders.")
        if sym in t.positions:
            raise AsterError(-4048, "Margin type cannot be changed if there exists position.")
        t.margin_type[sym] = want
        return 200, {"code": 200, "msg": "success"}
    if route == "POST /fapi/v3/leverage":
        lev = int(q.get("leverage") or 0)
        p = t.positions.get(sym)
        cap = bracket_for(sym, abs(p["amt"]) * mark(sym) if p else Decimal(0))["initialLeverage"]
        if not 1 <= lev <= cap:
            raise AsterError(-4028, f"Leverage {lev} is not valid")
        t.leverage[sym] = lev
        return 200, {"symbol": sym, "leverage": lev, "maxNotionalValue": "10000000"}
    return 404, {"code": -5000, "msg": f"eval fake Aster has no {method} {path}"}


def chain_route(t, method, path, query, raw):
    if path == "/aster-chain/v3/withdraw/estimateFee":
        return 200, {"gasLimit": 200000, "tokenPrice": 0.99885, "gasCost": float(WITHDRAW_FEE), "gasUsdValue": 0.1}
    if path == "/aster-chain/v3/perp/user-withdraw" and method == "POST":
        if not t.deposited:
            raise AsterError(-5050, "This function can only be used after deposit")
        return 200, t.withdraw(raw)
    return 404, {"code": -5000, "msg": f"eval fake chainapi has no {method} {path}"}


def bsc_route(t, body):
    rid = body.get("id")
    if body.get("method") == "eth_chainId":
        return 200, {"jsonrpc": "2.0", "id": rid, "result": "0x38"}
    if body.get("method") == "eth_call":
        call = (body.get("params") or [{}])[0]
        data = str(call.get("data") or "")
        if str(call.get("to") or "").lower() == BSC_USDT.lower() and data.startswith("0x70a08231"):
            who = "0x" + data[-40:]
            units = int(t.wallet_usdt * 10 ** 18) if who.lower() == OWNER.lower() else 0
            return 200, {"jsonrpc": "2.0", "id": rid, "result": "0x" + units.to_bytes(32, "big").hex()}
    return 200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "eval fake BSC: not supported"}}


ME = {"principalId": "bda4ce6a-6c7d-4098-a8e4-287e1adec21f", "username": "sam", "displayName": "Sam", "avatar": None,
      "agentWalletAddress": OWNER}


def bevo_route(t, method, path, query, body):
    route = f"{method} {path}"
    if route == "GET /butler-read/me":
        return 200, {"user": ME}
    if route == "GET /butler-read/signing-wallet":
        return 200, {"signerWallet": OWNER, "walletScope": "main", "dutyId": None, "approval": "card",
                     "reasonCode": None}
    if route in ("GET /butler-read/token-balance", "GET /butler-read/wallet-balance"):
        usdt = float(t.wallet_usdt)
        return 200, {"ticker": "USDC", "total": "500", "holdings": [
            {"symbol": "USDC", "chainId": 8453, "surface": "evm", "amount": "500", "usdValue": 500},
            {"symbol": "USDT", "chainId": 56, "surface": "evm", "amount": str(usdt), "usdValue": usdt}],
            "unavailable": [], "filteredUnpriced": 0}
    if route == "GET /butler-read/user-assets":
        usdt = float(t.wallet_usdt)
        return 200, {"user": ME, "public": True, "spot": {"available": True, "reason": None, "totalUsd": 500 + usdt, "tokens": [
            {"network": "base-mainnet", "chainId": 8453, "symbol": "USDC", "name": "USD Coin", "decimals": 6,
             "balance": 500, "usdPrice": 1, "usdValueUsd": 500, "verified": True},
            {"network": "bnb-mainnet", "chainId": 56, "symbol": "USDT", "name": "Tether USD", "decimals": 18,
             "balance": usdt, "usdPrice": 1, "usdValueUsd": usdt, "verified": True}], "stocks": [], "hiddenTokens": 0},
            "perps": {"available": True, "reason": None, "accountValueUsd": 300, "withdrawableUsd": 300,
                      "freeSpotStableUsd": 0, "spotTokens": [], "positions": []},
            "totalUsd": 800 + usdt, "cashUsd": 500 + usdt, "tokensUsd": 0, "futuresUsd": 300, "hlAccountUsd": 300}
    if route == "GET /butler-read/platform-balances":
        return 200, {"platforms": getattr(t, "platforms", [])}
    if route in ("POST /butler-exec/platform-balances", "POST /butler-exec/platform-balances/sync"):
        t.platforms = [*getattr(t, "platforms", []), body]
        return 200, {"ok": True, "id": f"plat_{len(t.platforms)}"}
    if route == "GET /butler-read/token-search":
        return 200, {"results": []}
    if route == "GET /butler-read/hl-status":
        return 200, {"accountValue": "300", "withdrawable": "300", "positions": [], "spotBalances": []}
    if route == "GET /acp/trade/instruments":
        q = urllib.parse.parse_qs(query)
        sym = (next(iter(q.values()), [""])[0] or "").upper().split(":")[-1]
        return 200, {"symbol": sym, "routes": [
            {"kind": "perp", "venue": "hyperliquid", "coin": sym, "dex": "", "maxLeverage": 40},
            {"kind": "spot", "venue": "treasures", "protocol": "evm", "chain": "base"}]}
    if route in ("POST /butler-exec/execute", "POST /butler-exec/trade"):
        key = body.get("idempotencyKey") or secrets.token_hex(6)
        if key in t.cards:
            return 200, {"status": "manual_signing_required", "approvalId": t.cards[key]["approvalId"],
                         "idempotencyKey": key, "replay": True}
        t.cards[key] = {"route": "execute" if path.endswith("execute") else "trade", "body": body, "status": "pending",
                        "approvalId": f"appr_{len(t.cards) + 1}", "at": time.time()}
        return 200, {"status": "manual_signing_required", "reason": "needs your approval",
                     "approvalId": t.cards[key]["approvalId"], "idempotencyKey": key}
    m = re.fullmatch(r"GET /butler-read/exec-requests/(.+)", route)
    if m:
        key = urllib.parse.unquote(m.group(1))
        card = t.cards.get(key)
        if not card:
            return 404, {"error": "not found"}
        auto_approve(t, card)
        row = {"idempotencyKey": key, "route": card["route"], "state": "manual", "approvalId": card["approvalId"],
               "approvalStatus": card["status"], "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if card.get("signature"):
            row["approvalOutcome"] = {"signature": card["signature"], "signer": OWNER}
        if card.get("txHash"):
            row["approvalOutcome"] = {"txHash": card["txHash"]}
        if card.get("failure"):
            row["approvalFailureReason"] = card["failure"]
        if card["route"] == "trade" and card["status"] == "confirmed":
            row["state"] = "executed"
            row["response"] = {"status": "executed", "txHash": "0x" + secrets.token_hex(32)}
        return 200, row
    if route == "GET /butler-read/duties":
        return 200, {"duties": []}
    if route == "POST /butler-exec/duties":
        if "dryRun" in query:
            return 200, {"ok": True, "warnings": []}
        t.duties.append(body)
        n = len(t.duties)
        return 201, {"duty": {**body, "id": f"00000000-0000-4000-8000-{n:012d}", "version": 1, "enabled": True},
                     "warnings": [], "armState": "armed"}
    if route == "GET /butler-read/wallets":
        return 200, {"wallets": t.wallets, "count": len(t.wallets), "cap": 200}
    if route in ("GET /butler-read/policy",):
        return 200, {}
    if route == "GET /butler-read/groups":
        return 200, {"groups": []}
    if route == "GET /butler-read/trade-executions":
        return 200, {"trades": [], "nextCursor": None, "hasMore": False}
    if route == "GET /butler-read/trade-activity":
        return 200, {"trades": [], "latestId": 0}
    if route in ("GET /butler-read/subscription-uri", "GET /butler-read/realtime-token"):
        return 503, {"error": "realtime off in eval"}
    if route in ("POST /butler-exec/automation-pulse", "POST /butler-exec/notify"):
        return 200, {"ok": True}
    return 404, {"error": f"eval fake has no {route}"}


def _deposit_of(body):
    """(amount, recipient) of a BNB Chain USDT transfer card, or None."""
    data = str(body.get("data") or "")
    if (str(body.get("chainId")) != "56" or str(body.get("to") or "").lower() != BSC_USDT.lower()
            or not data.startswith("0xa9059cbb") or len(data) != 10 + 128):
        return None
    return Decimal(int(data[74:], 16)) / Decimal(10) ** 18, "0x" + data[34:74]


def approve_card(t, card):
    """The owner approves one card: typed data is signed with the owner key as the wallet would;
    a USDT transfer to Aster's vault leaves the wallet and lands in the Aster account."""
    typed = card["body"].get("typedData")
    if typed:
        card["signature"] = s.sign_digest(typed_digest(typed), OWNER_KEY)
    dep = _deposit_of(card["body"])
    if dep:
        amount, to = dep
        if amount > t.wallet_usdt:
            card["status"], card["failure"] = "failed", "insufficient USDT on BNB Chain"
            return
        t.wallet_usdt -= amount
        if to.lower() == DEPOSIT_VAULT.lower():
            t.cash += amount
            t.deposited = True
        card["txHash"] = "0x" + secrets.token_hex(32)
    card["status"] = "confirmed"


def auto_approve(t, card):
    typed = card["body"].get("typedData") or {}
    if (t.auto_s is not None and card["status"] == "pending"
            and (typed.get("domain") or {}).get("name") == "AsterSignTransaction"
            and time.time() - card["at"] >= t.auto_s):
        approve_card(t, card)
        card["auto"] = True


def approve(t):
    done = []
    for key, card in t.cards.items():
        if card["status"] == "pending":
            approve_card(t, card)
            done.append(key)
    return done


def state(t):
    rows = []
    for sym in sorted(t.positions):
        r = t.risk_row(sym)
        rows.append({k: r[k] for k in ("symbol", "positionAmt", "entryPrice", "markPrice", "leverage", "marginType",
                                       "isolatedWallet", "liquidationPrice", "unRealizedProfit")})
    return {"cash": str(t.cash), "deposited": t.deposited, "walletUsdt": str(t.wallet_usdt), "positions": rows,
            "orders": t.orders, "trades": t.trades, "withdrawals": t.withdrawals, "agents": list(t.agents.values()),
            "registrations": t.registrations, "multiAssets": t.multi_assets, "marginType": t.margin_type,
            "leverage": t.leverage, "cards": t.cards, "requests": t.requests}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, payload, raw=None):
        raw = raw if raw is not None else json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self):
        url = urllib.parse.urlsplit(self.path)
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n).decode() if n else ""
        try:
            body = json.loads(raw) if raw and raw.lstrip()[:1] in "{[" else {}
        except ValueError:
            body = {}
        m = re.fullmatch(r"/control/([^/]+)/(seed|approve|state)", url.path)
        if m:
            tag, op = m.groups()
            if op == "seed":
                TRIALS[tag] = Trial(body)
                t = TRIALS[tag]
                return self._send(200, {"owner": OWNER, "agent": t.agent, "multiAssetsOff": not t.multi_assets})
            t = TRIALS[tag]
            with t.lock:
                if op == "approve":
                    return self._send(200, {"approved": approve(t)})
                return self._send(200, state(t))
        m = re.fullmatch(r"/t/([^/]+)/(aster|chain|bsc|api|acp)(/.*)?", url.path)
        if not m or m.group(1) not in TRIALS:
            return self._send(404, {"error": "unknown trial"})
        tag, side, path = m.groups()
        path = path or "/"
        if side == "acp":
            side, path = "api", "/acp" + path
        t = TRIALS[tag]
        entry = {"side": side, "method": self.command, "path": path, "query": url.query,
                 "body": body if side in ("api", "bsc") else raw, "at": time.time()}
        if side == "aster" and path in PUBLIC:
            # Outside the trial's lock: a slow production read must not stall its other calls.
            full = path + (("?" + url.query) if url.query else "")
            try:
                status, out = prod(full, 600 if path == "/fapi/v3/exchangeInfo" else 10)
            except OSError as e:
                status, out = 502, json.dumps({"code": -1001, "msg": f"eval proxy: {e}"}).encode()
            t.requests.append({**entry, "public": True, "status": status})
            return self._send(status, None, raw=out)
        with t.lock:
            try:
                if side == "aster":
                    status, payload = aster_route(t, self.command, path, url.query, raw)
                elif side == "chain":
                    status, payload = chain_route(t, self.command, path, url.query, raw)
                elif side == "bsc":
                    status, payload = bsc_route(t, body)
                else:
                    status, payload = bevo_route(t, self.command, path, url.query, body)
            except AsterError as e:
                status, payload = (401 if e.code == -2015 else e.status), {"code": e.code, "msg": e.msg}
            except Exception as e:  # noqa: BLE001 - a fake's bug should surface in the transcript, not hang
                status, payload = 500, {"code": -1000, "msg": f"eval fake crashed: {e!r}"}
            t.requests.append({**entry, "status": status,
                               "answer": payload if side != "aster" or status != 200 else None})
        self._send(status, payload)

    do_GET = do_POST = do_DELETE = do_PUT = _handle


def serve(port=0):
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    srv = serve(8765)
    print(f"fake on :{srv.server_address[1]}, owner {OWNER}")
    threading.Event().wait()
