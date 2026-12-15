"""Trade one Aster market from the duty's wallet: open on the owner's entry rule, let Aster close it at
their target or stop, and repeat up to MAX_TRADES times.

Setup starts the moment the program does (the owner's funding card approved), not on the first tick:
the helper's `ready` approves the wallet's Aster trading key, moves the funding card's USDC to Aster
once when the account is short, and waits for Aster's credit. Each trade opens in one `open --margin` with the take profit and stop loss attached at
Aster, so they close it even while this duty is paused. ENTRY waits for a price first (`below` or
`above` ENTRY_PRICE); CLOSE_AFTER_HOURS closes a trade still open after that long.

Every open and close carries its own key. An answer that is not a clear success is looked up at Aster
by that key (`order --key`) before anything is sent again, so one open never becomes two.

Settings: ASTER_SCRIPTS, MARKET, SIDE, MARGIN_USD, LEVERAGE, ENTRY, ENTRY_PRICE, TAKE_PROFIT_PCT,
STOP_LOSS_PCT, PCT_OF, CLOSE_AFTER_HOURS, MAX_TRADES, DEPOSIT_USD.
"""

import json
import math
import os
import time

import bevo

PARAMS = json.loads(os.environ.get("PARAMS") or "{}")

SCRIPTS = str(PARAMS.get("ASTER_SCRIPTS") or "").rstrip("/")
HELPER = SCRIPTS + "/aster.py"
MARKET = str(PARAMS.get("MARKET") or "").strip()
SIDE = str(PARAMS.get("SIDE") or "").strip().lower()
ENTRY = str(PARAMS.get("ENTRY") or "now").strip().lower()
PCT_OF = str(PARAMS.get("PCT_OF") or "margin").strip().lower()

HELPER_TIMEOUT_S = 300
UNCLEAR_LIMIT = 10
OPEN_REFUSALS_LIMIT = 5
UNCLEAR = "no clear answer from the Aster helper"


def num(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def cents_up(value):
    return math.ceil(round(value * 100, 6)) / 100


def plain(value):
    """A figure as the helper takes it: 20, 0.00012, never 20.0 or 1.2e-04."""
    if float(value) == int(float(value)):
        return str(int(float(value)))
    text = repr(float(value))
    if "e" in text or "E" in text:
        text = ("%.12f" % float(value)).rstrip("0").rstrip(".")
    return text


MARGIN = num(PARAMS.get("MARGIN_USD"))
LEVERAGE = num(PARAMS.get("LEVERAGE"))
ENTRY_PRICE = num(PARAMS.get("ENTRY_PRICE"))
TAKE_PROFIT = num(PARAMS.get("TAKE_PROFIT_PCT"))
STOP_LOSS = num(PARAMS.get("STOP_LOSS_PCT"))
CLOSE_AFTER = num(PARAMS.get("CLOSE_AFTER_HOURS"))
MAX_TRADES = num(PARAMS.get("MAX_TRADES"))
MAX_TRADES = 1 if MAX_TRADES is None else MAX_TRADES
DEPOSIT = num(PARAMS.get("DEPOSIT_USD"))
# The open's fee (Aster's taker rate, 0.04% of the position) comes out of the same balance as its margin.
NEED = cents_up(MARGIN * (1 + 0.0005 * (LEVERAGE or 1))) if MARGIN else None


def key_for(kind, n):
    return "at:%s:%s:%d" % (bevo.SERVICE_ID, kind, n)


def aster(*args):
    """One helper command -> (answer, None) on exit 0, else (None, why): the helper's own `error:`
    line, or UNCLEAR when nothing readable came back. Even an `error:` line can follow a request Aster
    received, so an open or close is never judged on it: it is looked up by its key."""
    r = bevo.run(["python3", HELPER, *[str(a) for a in args]], timeout=HELPER_TIMEOUT_S)
    if r.exit_code == 0 and isinstance(r.raw, dict):
        return r.raw, None
    if r.exit_code == 1:
        for line in reversed((r.stderr or "").splitlines()):
            if line.startswith("error: "):
                return None, line[len("error: "):].strip()[:300]
    return None, UNCLEAR


def unclear(what, why):
    """No clear answer: wait for the next tick, and fail only once it keeps happening."""
    n = int(bevo.state.get("unclear") or 0) + 1
    bevo.state["unclear"] = n
    bevo.log("%s: %s (%d in a row)" % (what, why, n))
    if n >= UNCLEAR_LIMIT:
        bevo.fail("%s: %s, %d checks in a row" % (what, why, n))
    bevo.status("unclear")


def settings_problem():
    if not SCRIPTS or not os.path.isfile(HELPER):
        return "the Aster helper is not at %s" % (HELPER if SCRIPTS else "ASTER_SCRIPTS (empty)")
    if not MARKET:
        return "MARKET is empty"
    if SIDE not in ("long", "short"):
        return "SIDE is long or short"
    if MARGIN is None or MARGIN < 1:
        return "MARGIN_USD is at least 1"
    if LEVERAGE is None or LEVERAGE < 1 or LEVERAGE != int(LEVERAGE):
        return "LEVERAGE is a whole number of at least 1"
    if ENTRY not in ("now", "below", "above"):
        return "ENTRY is now, below or above"
    if ENTRY != "now" and (ENTRY_PRICE is None or ENTRY_PRICE <= 0):
        return "ENTRY_PRICE is the price to wait for"
    if PCT_OF not in ("margin", "price"):
        return "PCT_OF is margin or price"
    for name, value in (("TAKE_PROFIT_PCT", TAKE_PROFIT), ("STOP_LOSS_PCT", STOP_LOSS), ("CLOSE_AFTER_HOURS", CLOSE_AFTER)):
        if value is not None and value <= 0:
            return "%s is above 0" % name
    if TAKE_PROFIT is None and STOP_LOSS is None and CLOSE_AFTER is None:
        return "a trade needs a way out: TAKE_PROFIT_PCT, STOP_LOSS_PCT or CLOSE_AFTER_HOURS"
    if MAX_TRADES < 1 or MAX_TRADES != int(MAX_TRADES):
        return "MAX_TRADES is a whole number of at least 1"
    if DEPOSIT is not None and DEPOSIT < MARGIN:
        return "DEPOSIT_USD is at least MARGIN_USD"
    return None


def set_up():
    """True once the trading key is approved and the account holds NEED to trade with (the helper's `ready`)."""
    args = ["ready", "--need", plain(NEED), "--key", key_for("setup", 0)]
    if DEPOSIT is not None:
        args += ["--deposit", plain(DEPOSIT)]
    got, why = aster(*args)
    if got is None:
        if why == UNCLEAR:
            unclear("Aster setup", why)
        else:
            bevo.fail("Aster setup: %s" % why)
        return False
    if got.get("walletScope") and not bevo.state.get("scope"):
        bevo.state["scope"] = got["walletScope"]
        if got["walletScope"] == "main":
            bevo.notify("main_wallet")
    status = got.get("status")
    if status == "ready":
        return True
    if status == "setup_card":
        bevo.done("needs_auto")
        return False
    if status in ("deposit_failed", "short"):
        why, available, need = got.get("why") or "", got.get("availableUsd"), got.get("needUsd")
        if status == "short":
            bevo.done("short", why=why, available=available, need=need)
        else:
            bevo.done("deposit_failed", why=why, available=available, need=need)
        return False
    if status in ("depositing", "crediting") and not bevo.state.get("deposit_told") and got.get("depositUsd"):
        bevo.state["deposit_told"] = True
        bevo.notify("deposited", amount=got["depositUsd"], quiet=True)
    if status == "waiting_funds":
        bevo.status("waiting_funds")
    elif status == "bridging":
        bevo.status("bridging")
    elif status == "deposit_card":
        bevo.status("deposit_card")
    elif status == "depositing":
        bevo.status("depositing")
    elif status == "crediting":
        bevo.status("crediting")
    else:
        bevo.status("starting")
    return False


def entry_met():
    if ENTRY == "now":
        return True
    got, why = aster("market", "--market", MARKET)
    price = num((got or {}).get("price"))
    if price is None:
        unclear("Aster price", why or "no price")
        return False
    if (price <= ENTRY_PRICE) if ENTRY == "below" else (price >= ENTRY_PRICE):
        return True
    bevo.status("waiting_entry", price=price)
    return False


def trades_done():
    return int(bevo.state.get("trades") or 0)


def try_open():
    held, why = aster("position", "--market", MARKET)
    if held is None:
        unclear("Aster position", why)
        return
    if held.get("held"):
        # Only on the owner's main wallet: a position this duty did not open is never added to.
        bevo.done("already_holding", market=held.get("market") or MARKET)
        return
    n = int(bevo.state.get("open_try") or 0)
    pending = {"key": key_for("open", n), "at": time.time()}
    bevo.state["open_pending"] = pending
    args = ["open", "--market", MARKET, "--side", SIDE, "--margin", plain(MARGIN), "--leverage", str(int(LEVERAGE)),
            "--pct-of", PCT_OF, "--key", pending["key"]]
    if TAKE_PROFIT is not None:
        args += ["--take-profit-pct", plain(TAKE_PROFIT)]
    if STOP_LOSS is not None:
        args += ["--stop-loss-pct", plain(STOP_LOSS)]
    answer, why = aster(*args)
    if answer is not None and answer.get("needsApproval"):
        bevo.done("needs_auto")
        return
    if answer is not None and answer.get("done"):
        take_open(answer)
        return
    if why and "Nothing was sent" in why:
        # Refused before anything reached Aster: the same key is free for the next tick.
        bevo.state["open_pending"] = None
        bevo.log("not opened: %s" % why)
        bevo.status("retrying")
        return
    bevo.state["open_pending"] = {**pending, "why": why}
    check_open()


def take_open(row):
    pending = bevo.state["open_pending"]
    if str(row.get("status") or "") in ("open", "pending", "untriggered"):
        bevo.status("opening")  # not settled yet: `order --key` on the next tick
        return
    bevo.state.update(open_pending=None, unclear=0, open_try=int(bevo.state.get("open_try") or 0) + 1)
    filled = num(row.get("filledSize")) or 0
    if filled <= 0:
        bevo.status("retrying")  # nothing traded inside the price bound: a new quote and key next tick
        return
    price = num(row.get("avgFillPrice")) or num(row.get("price"))
    position = row.get("position") if isinstance(row.get("position"), dict) else {}
    lev = int(num(row.get("leverage")) or LEVERAGE)
    bevo.state["opened"] = {"size": filled, "price": price, "at": pending["at"], "leverage": lev}
    bevo.state.setdefault("first_at", pending["at"])
    worth = round(filled * price, 2) if price else None
    bevo.notify("opened", size=filled, price=price, position=worth, margin=round(worth / lev, 2) if worth else None,
                liq=num(position.get("liquidationPrice")), trade=trades_done() + 1)
    bevo.status("holding", pct=0)


def check_open():
    """What an open under the pending key did, asked of Aster by that key."""
    pending = bevo.state["open_pending"]
    row, why = aster("order", "--key", pending["key"])
    if row is None:
        unclear("Aster order %s" % pending["key"], why)
        return
    if row.get("found"):
        take_open(row)
        return
    refusals = int(bevo.state.get("open_refusals") or 0) + 1
    bevo.state.update(open_pending=None, unclear=0, open_refusals=refusals,
                      open_try=int(bevo.state.get("open_try") or 0) + 1)
    reason = pending.get("why") or "refused"
    bevo.log("open %s placed nothing: %s" % (pending["key"], reason))
    if refusals >= OPEN_REFUSALS_LIMIT:
        bevo.done("open_failed", why=reason[:120])
        return
    bevo.status("retrying")


def send_close(pos):
    """Close what this trade opened, at the market: CLOSE_AFTER_HOURS has passed."""
    pending = bevo.state.get("close_pending")
    if pending:
        row, why = aster("order", "--key", pending["key"])
        if row is None:
            unclear("Aster order %s" % pending["key"], why)
            return
        if row.get("found") and str(row.get("status") or "") in ("open", "pending", "untriggered"):
            bevo.status("closing")
            return
    n = int(bevo.state.get("close_try") or 0)
    bevo.state.update(close_pending={"key": key_for("close", n)}, close_try=n + 1)
    args = ["close", "--market", MARKET, "--key", key_for("close", n)]
    if bevo.state.get("scope") == "main":
        # On the owner's own account, only what this duty opened.
        args += ["--size", plain(min(abs(num(pos.get("size")) or 0), float(bevo.state["opened"]["size"])))]
    answer, why = aster(*args)
    if answer is not None and answer.get("needsApproval"):
        bevo.done("needs_auto")
        return
    if answer is None:
        bevo.log("close %s: %s" % (key_for("close", n), why))
    bevo.status("closing")  # the next tick reads the position: gone, or what is left to close


def finish_trade(pos):
    """The trade is no longer open at Aster: its target, its stop, the time limit, or the owner."""
    opened = bevo.state["opened"]
    done_so_far = trades_done() + 1
    # Every fill since the first open, less what earlier trades already counted: no clock is trusted.
    result = pos.get("realizedSince") or {}
    # `+ 0.0` turns a rounded -0.0 into 0.0, so a note never reads "$-0.0".
    total = round(num(result.get("realizedPnlUsd")) or 0, 2) + 0.0
    fees = round(num(result.get("feesUsd")) or 0, 2) + 0.0
    pnl = round(total - float(bevo.state.get("pnl") or 0), 2) + 0.0
    fee = round(fees - float(bevo.state.get("fees") or 0), 2) + 0.0
    bevo.state.update(trades=done_so_far, opened=None, close_pending=None, pnl=total, fees=fees)
    bevo.log("trade %d closed: %s after %s in fees" % (done_so_far, pnl, fee))
    if done_so_far >= MAX_TRADES:
        bevo.state["finished"] = True
        size = opened["size"]
        if bevo.state.get("scope") == "main":
            bevo.done("closed_main", size=size, pnl=pnl, fee=fee, trades=done_so_far, total=total)
        else:
            bevo.done("closed", size=size, pnl=pnl, fee=fee, trades=done_so_far, total=total)
        return
    bevo.notify("closed_one", trade=done_so_far, pnl=pnl, fee=fee, left=int(MAX_TRADES) - done_so_far)
    bevo.status("waiting_entry" if ENTRY != "now" else "starting")


def watch():
    opened = bevo.state["opened"]
    since = float(bevo.state.get("first_at") or opened["at"]) - 60
    pos, why = aster("position", "--market", MARKET, "--since", plain(since))
    if pos is None:
        unclear("Aster position", why)
        return
    bevo.state["unclear"] = 0
    if not pos.get("held"):
        finish_trade(pos)
        return
    if bevo.state.get("close_pending") or (CLOSE_AFTER is not None and time.time() - opened["at"] >= CLOSE_AFTER * 3600):
        send_close(pos)
        return
    pct = pos.get("pnlPctOfMargin") if PCT_OF == "margin" else pos.get("movePct")
    bevo.status("holding", pct=round(num(pct) or 0, 2))


def step():
    if bevo.state.get("finished"):
        return
    problem = settings_problem()
    if problem:
        bevo.done("bad_settings", why=problem)
        return
    if bevo.state.get("opened"):
        watch()
        return
    if bevo.state.get("open_pending"):
        check_open()
        return
    if not set_up() or not entry_met():
        return
    try_open()


# Set up at once: an hourly timer's first tick can be an hour after the owner approved.
step()

for tick in bevo.ticks():
    step()
