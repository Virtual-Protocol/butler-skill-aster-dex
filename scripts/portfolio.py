#!/usr/bin/env python3
"""What one wallet holds in its Aster futures account, as the Butler's `portfolio/v1`. Read-only:
it never signs with the wallet and never writes the vault.

    portfolio.py [positions|orders|balances] [--walletid <id>] --address 0x...

Aster shows an account only to a key the wallet approved, so the read goes under the trading key
aster.py keeps in the vault for that wallet. No approved key there means this butler never set
the wallet up (`not_used`), and neither does an account Aster has seen no deposit for yet; a key
Aster no longer takes is `NO_CREDENTIAL`.
"""
import datetime
import json
import os
import re
import sys
import time

# A `__pycache__` beside the scripts would read as a changed install, which the sync refuses to run.
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aster  # noqa: E402

LIMIT = 50
BOUND = 1e15
TIMEOUT = 6
ORDER_TYPES = {"STOP_MARKET": "sl", "TAKE_PROFIT_MARKET": "tp", "LIMIT": "limit"}


class Failure(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _num(value, low=-BOUND):
    try:
        n = float(aster.D(value))
    except Exception:
        return None
    return n if low <= n <= BOUND else None


def _iso(value):
    """Aster's timestamp (milliseconds, seconds or ISO) as ISO-8601 with an offset, else None."""
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})", value):
        return value
    try:
        secs = float(value)
    except (TypeError, ValueError):
        return None
    if secs > 1e11:
        secs /= 1000
    try:
        return datetime.datetime.fromtimestamp(secs, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _unit(market):
    return (aster._coin(market) or "units")[:20]


def _position(p, stops):
    row = aster._position_row(p, stops)
    side = str(p.get("positionSide") or "BOTH").upper()
    key = p["symbol"] if side == "BOTH" else f"{p['symbol']}-{side}"
    liquidation = row["liquidationPrice"]
    notional = _num(p.get("notional"))
    details = [("Leverage", row["leverage"]), ("Margin mode", row["marginMode"]),
               ("Margin (USD)", aster._text(aster.D(row["marginUsd"]))),
               ("Size (USD)", None if notional is None else aster._text(aster.D(abs(notional)))),
               ("Liquidation price", None if liquidation is None else aster._text(aster.D(liquidation))),
               ("Stop loss", row.get("stopLoss")), ("Take profit", row.get("takeProfit"))]
    return {"id": str(key)[:120], "market": str(p["symbol"])[:120], "outcome": None, "side": row["side"],
            "size": abs(_num(p.get("positionAmt")) or 0), "unit": _unit(p["symbol"]),
            "entryPrice": _num(p.get("entryPrice"), 0), "markPrice": _num(p.get("markPrice"), 0),
            "valueUsd": _num(aster._position_worth(row), 0), "pnlUsd": _num(p.get("unRealizedProfit")),
            "details": [{"label": label, "value": str(value)[:120]} for label, value in details
                        if value not in (None, "", "0")]}


def _order(o, held):
    kind = o.get("type") or o.get("origType")
    trigger = _num(o.get("stopPrice"), 0)
    size = _num(o.get("origQty"), 0) or 0
    # A stop placed with closePosition has no quantity of its own: it closes whatever is held.
    if not size and str(o.get("closePosition")).lower() == "true":
        size = held.get(o.get("symbol"), 0)
    return {"id": str(o["orderId"])[:120], "market": str(o["symbol"])[:120], "outcome": None,
            "side": "sell" if str(o.get("side")).lower() == "sell" else "buy",
            "type": ORDER_TYPES.get(kind) or ("stop" if trigger else "other"),
            "price": trigger or _num(o.get("price"), 0) or None, "size": size, "unit": _unit(o["symbol"]),
            "filled": _num(o.get("executedQty") or 0, 0), "reservedUsd": None,
            "placedAt": _iso(o.get("time") or o.get("updateTime"))}


def to_portfolio(wallet, account, positions, orders, as_of=None):
    """Aster's three reads as `portfolio/v1`. `valueUsd` is the futures account's equity
    (totalMarginBalance): its USDT plus the open positions' unrealised profit or loss. A
    position's own `valueUsd` is the money in it (margin plus unrealised PnL), so the row's free cash
    (`availableUsd`) and its positions add up to that equity; its size in dollars is a detail."""
    held = [p for p in positions or [] if _num(p.get("positionAmt"))]
    sizes = {p["symbol"]: abs(_num(p["positionAmt"])) for p in held}
    stops = [r for r in (aster._order_row(o) for o in orders or []) if r["type"] in aster.STOP_TYPES]
    return {"wallet": wallet, "asOf": as_of or _iso(time.time()), "currency": "USD",
            "valueUsd": max(_num(account.get("totalMarginBalance")) or 0, 0),
            "availableUsd": _num(account.get("availableBalance")),
            "positions": [_position(p, stops) for p in held[:LIMIT]],
            "orders": [_order(o, sizes) for o in (orders or [])[:LIMIT]]}


def get_account(fetch):
    return fetch("/fapi/v3/account") or {}


def get_positions(fetch):
    return [p for p in fetch("/fapi/v3/positionRisk") or [] if _num(p.get("positionAmt"))]


def get_open_orders(fetch):
    # Stops wait here too, as STOP_MARKET and TAKE_PROFIT_MARKET orders.
    return fetch("/fapi/v3/openOrders") or []


def _failure(err):
    text = str(err)
    if text == aster.NOT_DEPOSITED:
        return Failure("NOT_DEPOSITED", "Aster has seen no deposit for this wallet yet")
    if text in (aster.KEY_REFUSED, aster.NEEDS_SETUP):
        return Failure("NO_CREDENTIAL", "Aster no longer takes this butler's trading key for the wallet (expired or "
                                        "removed); `aster.py setup` approves a new one")
    if isinstance(err, aster.ApiError):
        if err.status in (418, 429) or err.code == -1003:
            return Failure("RATE_LIMITED", "Aster is rate limiting this butler; the next sync reads it again")
        if err.status == 401:
            return Failure("CREDENTIAL_INVALID", "Aster refused this butler's trading key for the wallet; "
                                                 "`aster.py setup` approves a new one")
        if err.status >= 500 or err.status == 403:
            return Failure("VENUE_DOWN", f"Aster answered {err.status}")
        return Failure("UNEXPECTED", text[:200])
    return Failure("VENUE_DOWN", text[:200])


def guarded(do):
    """`do()` with every Aster call on a short timeout, and a refusal as the contract's Failure."""
    real = aster._http
    aster._http = lambda method, url, body=None, timeout=TIMEOUT: real(method, url, body,
                                                                      timeout=min(timeout, TIMEOUT))
    try:
        return do()
    except aster.Refused as e:
        raise _failure(e) from None
    finally:
        aster._http = real


def agent(address):
    """The approved trading key this butler keeps for `address`, or None when it holds none."""
    try:
        got = aster._vault("read", address)
    except aster.Refused as e:
        raise Failure("NO_CREDENTIAL", str(e)[:200])
    if got.get("state") == "pending":
        raise Failure("NO_CREDENTIAL", "this butler's vault is not restored from the owner's phone yet")
    c = got.get("agent") if isinstance(got.get("agent"), dict) else {}
    if not c.get("key") or not c.get("approved"):
        return None
    # aster.signed reads the key through this cache, so the vault is read once a run.
    aster._CREDS[address] = dict(c)
    return c


def session_fetch(address):
    """A reader for `address`'s futures account, or None when this butler holds no key for it."""
    if agent(address) is None:
        return None
    return lambda path, params=(): guarded(lambda: aster.signed(address, "GET", path, params))


def read(address, what=None, fetch=None):
    fetch = fetch or session_fetch(address)
    if fetch is None:
        return {"ok": True, "status": "not_used"}
    try:
        if what == "balances":
            whole = to_portfolio(address, get_account(fetch), [], [])
            data = {"valueUsd": whole["valueUsd"], "availableUsd": whole["availableUsd"]}
        else:
            account = get_account(fetch) if what is None else {}
            whole = to_portfolio(address, account, get_positions(fetch), get_open_orders(fetch))
            data = whole if what is None else {what: whole[what]}
    except Failure as e:
        if e.code == "NOT_DEPOSITED":
            return {"ok": True, "status": "not_used"}
        raise
    return {"ok": True, "status": "done", "data": data}


def _args(argv):
    what, address, i = None, None, 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("positions", "orders", "balances") and what is None and i == 0:
            what = arg
        elif arg == "--address" and i + 1 < len(argv):
            address, i = argv[i + 1], i + 1
        elif arg == "--walletid" and i + 1 < len(argv):
            i += 1
        else:
            raise Failure("BAD_ARGS", f"unknown argument {arg}"[:200])
        i += 1
    if not address or not re.fullmatch(r"0x[0-9a-fA-F]{40}", address):
        raise Failure("BAD_ARGS", "--address is the wallet's 0x address")
    return what, address.lower()


def main(argv):
    try:
        what, address = _args(argv)
        out = read(address, what)
    except Failure as e:
        out = {"ok": False, "status": "error", "data": None, "error": {"code": e.code, "message": str(e)[:200]}}
    except Exception as e:
        out = {"ok": False, "status": "error", "data": None,
               "error": {"code": "UNEXPECTED", "message": f"{type(e).__name__}: {e}"[:200]}}
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
