#!/usr/bin/env python3
"""Closing a duty wallet out of Aster futures, for the Butler's teardown (`metadata.butler.venue`).

    venue.py precheck --walletid <id> --address 0x... --json
    venue.py withdraw --walletid <id> --address 0x... (--all|--cash) --json

`precheck` says what the wallet's Aster futures account still holds and changes nothing.
`withdraw` cancels every order (stops too), with `--all` closes every position at the market,
and sends the free USDT to that same wallet on BNB Chain, never anywhere else. It is safe to run
again: each run starts from what Aster holds now.

Aster shows an account only to a key the wallet approved, so both read under the trading key
aster.py keeps in the vault for the wallet. A withdrawal takes two signatures from the wallet
itself; `withdraw` has the duty's wallet give both, hands-free, and only as the one the Butler
pinned.
"""
import json
import os
import re
import sys
import time
from decimal import Decimal

# A `__pycache__` beside the scripts would read as a changed install, which the Butler refuses to run.
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aster  # noqa: E402
import portfolio  # noqa: E402

VENUE = "aster-dex"
ROWS_MAX = 200
CENT = Decimal("0.01")
# The Butler kills a venue command at 120 s; what is not done by then is done on the next run.
BUDGET = 90
CASH_TITLE = "USDT to this wallet on BNB Chain"
DUST_TITLE = "Aster balance no larger than Aster's withdrawal fee"


def _usd(value):
    return float(max(aster.D(value or 0), Decimal(0)).quantize(CENT))


def _unreadable(reason):
    return {"venue": VENUE, "readable": False, "reason": str(reason)[:200], "freeUsd": 0, "inTransitUsd": 0,
            "positions": [], "orders": []}


def _empty():
    return {"venue": VENUE, "readable": True, "reason": None, "freeUsd": 0, "inTransitUsd": 0,
            "positions": [], "orders": []}


def _free(account):
    """The USDT a withdrawal can take out now, exactly as Aster gives it: rounding it down to the
    cent would leave the rest at Aster for good."""
    usdt = next((a for a in account.get("assets") or [] if a.get("asset") == "USDT"), {})
    most = aster.D(usdt.get("maxWithdrawAmount") or account.get("maxWithdrawAmount") or 0)
    return max(most, Decimal(0))


def _title(p):
    row = aster._position_row(p)
    return f"{row['market']} {row['side']} {row['size']}", _usd(aster._position_worth(row))


def precheck(address, fetch=None):
    """`freeUsd` is what would reach the wallet: Aster takes its fee out of the amount withdrawn.
    Aster keeps no deposit or withdrawal list the helper reads, so nothing is in transit."""
    try:
        fetch = fetch or portfolio.session_fetch(address)
        if fetch is None:
            return _empty()
        free = _free(portfolio.get_account(fetch))
        positions = portfolio.get_positions(fetch)
        orders = portfolio.get_open_orders(fetch)
        fee = portfolio.guarded(aster._withdraw_fee) if free >= CENT else Decimal(0)
    except portfolio.Failure as e:
        if e.code == "NOT_DEPOSITED":
            return _empty()
        return _unreadable(f"Aster could not be read for this wallet ({e.code}): {e}")
    if len(positions) > ROWS_MAX or len(orders) > ROWS_MAX:
        return _unreadable("too many positions or orders to list")
    out = {"venue": VENUE, "readable": True, "reason": None, "freeUsd": float(max(free - fee, Decimal(0))),
           "inTransitUsd": 0, "positions": [], "orders": []}
    for p in positions:
        title, value = _title(p)
        out["positions"].append({"key": str(p["symbol"]), "title": title, "valueUsd": value, "closable": True})
    out["orders"] = [{"key": r["orderId"], "title": r["what"], "reservedUsd": None}
                     for r in map(aster._order_row, orders)]
    # No more than Aster's own fee can never be withdrawn; it is shown, and never holds a delete up.
    if free >= CENT and free <= fee:
        out["held"] = [{"key": "dust", "title": DUST_TITLE, "valueUsd": _usd(free)}]
    return out


def _at_once(sign_now):
    """A signature the duty's wallet did not give by itself is a card for the owner; a teardown
    never waits for one (aster.py would wait 100 s, past the Butler's limit)."""
    def sign(*args, **kwargs):
        return sign_now(*args, **{**kwargs, "wait_s": 0})
    return sign


def withdraw(address, everything, now=time.time):
    mode = "all" if everything else "cash"
    out = {"venue": VENUE, "mode": mode, "moved": [], "pending": [], "kept": []}
    started = now()
    stamp = int(started)
    # Teardown runs outside the duty's own session: the wallet still signs as the duty, by itself.
    aster.IN_DUTY = True
    aster._sign_now = _at_once(aster._sign_now)
    if portfolio.agent(address) is None:
        return out

    try:
        live = aster._open_orders(address)
    except aster.Refused as e:
        if str(e) == aster.NOT_DEPOSITED:
            return out
        raise
    for o in live:
        try:
            aster.cancel_orders(address, [{"symbol": o["market"], "orderId": o["orderId"]}])
        except aster.Refused as e:
            out["kept"].append({"key": o["orderId"], "title": f"order not cancelled ({e})"[:200], "valueUsd": 0,
                                "reason": "close_failed"})

    for p in aster._positions(address):
        name = str(p["symbol"])
        title, value = _title(p)
        if not everything:
            out["kept"].append({"key": name, "title": title, "valueUsd": value, "reason": "position_kept"})
            continue
        if now() - started > BUDGET:
            out["pending"].append({"key": name, "title": title, "valueUsd": value, "approvalId": None})
            continue
        try:
            row = aster.close_position(address, name, slippage=str(aster.MAX_SLIPPAGE_PCT),
                                       key=f"teardown-{stamp}-{name}", place=True)
        except aster.Refused as e:
            delisted = "lists no USDT perpetual" in str(e)
            out["kept"].append({"key": name, "title": f"{title}: {e}"[:200], "valueUsd": value,
                                "reason": "not_closable" if delisted else "close_failed"})
            continue
        if row.get("stillOpen"):
            why = (f"nothing filled within {aster.MAX_SLIPPAGE_PCT}% of the price"
                   if row.get("outcome") == "nothing filled" else "only part of it filled")
            out["kept"].append({"key": name, "title": f"{title}: {why}", "valueUsd": value, "reason": "close_failed"})
        else:
            out["moved"].append({"key": name, "title": f"closed {title}", "valueUsd": value, "txHash": None})

    free = _free(aster.signed(address, "GET", "/fapi/v3/account"))
    if free < CENT:
        return out
    fee = aster._withdraw_fee()
    if free <= fee:
        out["kept"].append({"key": "dust", "title": DUST_TITLE, "valueUsd": _usd(free), "reason": "below_minimum"})
        return out
    cash = {"key": "cash", "title": CASH_TITLE, "valueUsd": float(free - fee)}
    try:
        prepared = aster.withdraw(address, aster._text(free), f"teardown-{stamp}-withdraw")
        got = aster._hands_free(address, prepared)
    except aster.Refused as e:
        out["kept"].append({**cash, "title": f"{cash['title']}: {e}"[:200], "reason": "refused"})
        return out
    if not got.get("done"):
        # The duty's wallet did not give one of the two signatures by itself: nothing left Aster.
        out["kept"].append({**cash, "title": f"{cash['title']}: the wallet did not sign by itself", "reason": "refused"})
    elif got.get("hash"):
        out["moved"].append({**cash, "txHash": str(got["hash"])})
    else:
        out["pending"].append({**cash, "approvalId": None})
    return out


def _args(argv):
    if not argv or argv[0] not in ("precheck", "withdraw"):
        raise aster.Refused("the command is precheck or withdraw")
    cmd, address, mode, i = argv[0], None, None, 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--address" and i + 1 < len(argv):
            address, i = argv[i + 1], i + 1
        elif arg == "--walletid" and i + 1 < len(argv):
            i += 1
        elif arg in ("--all", "--cash") and cmd == "withdraw" and mode is None:
            mode = arg
        elif arg != "--json":
            raise aster.Refused(f"unknown argument {arg}")
        i += 1
    # The Butler asks about a duty's Solana wallet too; Aster has no account for one.
    if address and re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", address):
        return cmd, None, mode == "--all"
    if not address or not re.fullmatch(r"0x[0-9a-fA-F]{40}", address):
        raise aster.Refused("--address is the wallet's 0x or Solana address")
    if cmd == "withdraw" and mode is None:
        raise aster.Refused("withdraw takes --all or --cash")
    pinned = os.environ.get("BEVO_SIGNER_ADDRESS")
    if cmd == "withdraw" and (not pinned or pinned.lower() != address.lower()):
        raise aster.Refused("withdraw runs only for the wallet the Butler pinned (BEVO_SIGNER_ADDRESS)")
    return cmd, address.lower(), mode == "--all"


def main(argv):
    cmd = argv[0] if argv else ""
    try:
        cmd, address, everything = _args(argv)
        if address is None:
            out = (_empty() if cmd == "precheck" else
                   {"venue": VENUE, "mode": "all" if everything else "cash", "moved": [], "pending": [], "kept": []})
        else:
            out = precheck(address) if cmd == "precheck" else withdraw(address, everything)
    except Exception as e:
        if cmd != "precheck":
            # Not the contract's shape on purpose: the Butler then treats the venue as not emptied.
            sys.stderr.write(f"error: {e}\n")
            return 1
        out = _unreadable(f"{type(e).__name__}: {e}")
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
