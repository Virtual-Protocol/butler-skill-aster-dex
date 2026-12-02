"""`templates/aster-trade/duty.py` against a stand-in `bevo` and a scripted Aster helper.

Each test runs the program to the end of its ticks, or to `bevo.done()`, and reads what it sent:
helper commands, notes and status lines. The stand-in helper closes a position at its target or stop
the way Aster does, when the price crosses it.
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DUTY = ROOT / "templates" / "aster-trade" / "duty.py"
RECIPE = json.loads((ROOT / "templates" / "aster-trade" / "recipe.json").read_text())
SERVICE = "0b6f6a51-8a7e-4c39-9a2c-9d1c1f6f0c11"


class Result:
    def __init__(self, exit_code, raw=None, stderr=""):
        self.exit_code, self.raw, self.stderr = exit_code, raw, stderr


class Done(SystemExit):
    pass


def args_of(words):
    out, i = {}, 1
    while i < len(words):
        if i + 1 < len(words) and not words[i + 1].startswith("--"):
            out[words[i]] = words[i + 1]
            i += 2
        else:
            out[words[i]] = True
            i += 1
    return out


class Aster:
    """A small Aster account behind the helper's duty commands."""

    def __init__(self, available=50.0, mark=100.0, scope="duty", signed_in=False, positions=None):
        self.available, self.mark, self.scope, self.signed_in = available, mark, scope, signed_in
        self.positions = positions or []
        self.orders, self.calls, self.script = {}, [], {}
        self.deposit_steps = []      # what `ready` answers while short, in turn, before the credit lands
        self.realized = []           # (time, pnl, fee) of closing fills

    def answer(self, words):
        self.calls.append(words)
        planned = self.script.get(words[0])
        if planned:
            got = planned.pop(0)
            got = got(words) if callable(got) else got
            if got is not None:
                return got
        return getattr(self, "do_" + words[0])(args_of(words))

    def stops_hit(self):
        """Aster's own target and stop: they close the position once the price crosses them."""
        for p in list(self.positions):
            long = p["side"] == "long"
            tp, sl = p.get("tp"), p.get("sl")
            if (tp and (self.mark >= tp if long else self.mark <= tp)) or (sl and (self.mark <= sl if long else self.mark >= sl)):
                self.close(p, p["size"])

    def close(self, p, size):
        pnl = (self.mark - p["entry"]) * size * (1 if p["side"] == "long" else -1)
        self.realized.append((time.time(), round(pnl, 4), 0.01))
        p["size"] = round(p["size"] - size, 8)
        if p["size"] <= 1e-9:
            self.positions.remove(p)
        self.available += p["margin"] + pnl
        return pnl

    def do_ready(self, a):
        out = {"walletScope": self.scope, "needUsd": float(a["--need"]), "availableUsd": self.available}
        if not self.signed_in:
            self.signed_in = True
        if self.available >= float(a["--need"]):
            return Result(0, {"status": "ready", **out})
        if self.deposit_steps:
            return Result(0, {"status": self.deposit_steps.pop(0), "depositUsd": 25.0, **out})
        return Result(0, {"status": "short", **out})

    def do_market(self, a):
        return Result(0, {"market": "BTCUSDT", "price": self.mark})

    def do_position(self, a):
        self.stops_hit()
        p = next((p for p in self.positions if p["market"] == "BTCUSDT"), None)
        out = {"market": "BTCUSDT", "held": p is not None}
        if p:
            move = (self.mark - p["entry"]) / p["entry"] * 100 * (1 if p["side"] == "long" else -1)
            out.update(size=p["size"], entryPrice=p["entry"], markPrice=self.mark, leverage=p["lev"],
                       movePct=round(move, 4), pnlPctOfMargin=round(move * p["lev"], 4))
        if "--since" in a:
            since = float(a["--since"])
            rows = [r for r in self.realized if r[0] >= since]
            out["realizedSince"] = {"fills": len(rows), "realizedPnlUsd": sum(r[1] for r in rows),
                                    "feesUsd": sum(r[2] for r in rows), "closedSize": 0}
        return Result(0, out)

    def do_open(self, a):
        assert "--margin" in a and "--size" not in a, a
        margin, lev = float(a["--margin"]), int(a["--leverage"])
        if margin > self.available:
            return Result(1, None, f"error: not opened: it needs ${margin}; only ${self.available} is available. Nothing was sent")
        size = round(margin * lev / self.mark, 4)
        scale = lev if a.get("--pct-of", "margin") == "margin" else 1
        sign = 1 if a["--side"] == "long" else -1
        tp = self.mark * (1 + sign * float(a["--take-profit-pct"]) / 100 / scale) if "--take-profit-pct" in a else None
        sl = self.mark * (1 - sign * float(a["--stop-loss-pct"]) / 100 / scale) if "--stop-loss-pct" in a else None
        self.available -= margin
        self.positions.append({"market": "BTCUSDT", "side": a["--side"], "size": size, "entry": self.mark, "lev": lev,
                               "margin": margin, "tp": tp, "sl": sl})
        row = {"orderId": "o%d" % len(self.orders), "key": a["--key"], "status": "filled", "filledSize": size,
               "avgFillPrice": self.mark, "leverage": lev}
        self.orders[a["--key"]] = row
        return Result(0, {"done": True, "action": "open", **row, "position": {"liquidationPrice": 80.5}})

    def do_close(self, a):
        p = self.positions[0]
        size = float(a.get("--size") or p["size"])
        self.close(p, size)
        row = {"orderId": "c%d" % len(self.orders), "key": a["--key"], "status": "filled", "filledSize": size}
        self.orders[a["--key"]] = row
        return Result(0, {"done": True, "action": "close", **row})

    def do_order(self, a):
        row = self.orders.get(a["--key"])
        return Result(0, {"found": True, **row} if row else {"found": False})


class FakeBevo(types.ModuleType):
    def __init__(self, ondo, ticks, state, marks=None):
        super().__init__("bevo")
        self.SERVICE_ID = SERVICE
        self.ondo, self.n_ticks, self.state = ondo, ticks, state
        self.marks = list(marks or [])
        self.notes, self.statuses, self.fails, self.logs, self.dones, self.runs = [], [], [], [], [], []

    def run(self, argv, timeout=300):
        self.runs.append(argv)
        assert argv[0] == "python3" and argv[1].endswith("/aster.py"), argv
        return self.ondo.answer(list(argv[2:]))

    def ticks(self):
        for _ in range(self.n_ticks):
            if self.marks:
                self.ondo.mark = self.marks.pop(0)
            yield object()

    def status(self, name, **values):
        self.statuses.append((name, values))

    def notify(self, name, quiet=False, push=None, **values):
        self.notes.append((name, values))

    def fail(self, reason):
        self.fails.append(reason)

    def log(self, line):
        self.logs.append(line)

    def done(self, name=None, **values):
        self.dones.append((name, values))
        raise Done(0)


PARAMS = {"MARKET": "BTC", "SIDE": "long", "MARGIN_USD": 20, "LEVERAGE": 2, "TAKE_PROFIT_PCT": 5, "STOP_LOSS_PCT": 3}


def run(ondo, ticks=3, params=None, helper=True, state=None, marks=None, drop=()):
    with tempfile.TemporaryDirectory() as scripts:
        if helper:
            (pathlib.Path(scripts) / "aster.py").write_text("")
        settings = {"ASTER_SCRIPTS": scripts, **PARAMS, **(params or {})}
        for name in drop:
            settings.pop(name, None)
        fake = FakeBevo(ondo, ticks, state if state is not None else {}, marks)
        old_bevo, saved = sys.modules.get("bevo"), os.environ.get("PARAMS")
        sys.modules["bevo"] = fake
        os.environ["PARAMS"] = json.dumps(settings)
        try:
            exec(compile(DUTY.read_text(), str(DUTY), "exec"), {"__name__": "__main__"})
        except Done:
            pass
        finally:
            if saved is None:
                os.environ.pop("PARAMS", None)
            else:
                os.environ["PARAMS"] = saved
            if old_bevo is None:
                sys.modules.pop("bevo", None)
            else:
                sys.modules["bevo"] = old_bevo
        return fake


def commands(ondo, name):
    return [c for c in ondo.calls if c[0] == name]


def opt(words, name):
    return words[words.index(name) + 1] if name in words else None


class AsterTradeTest(unittest.TestCase):
    def test_sets_up_before_the_first_tick_and_ondo_closes_it_at_the_target(self):
        ondo = Aster(available=0)
        ondo.deposit_steps = ["depositing", "crediting"]

        def credit(words):
            if not ondo.deposit_steps:
                ondo.available = 25.0
            return None
        ondo.script["ready"] = [None, None, credit, None]
        fake = run(ondo, ticks=4, marks=[100.0, 100.0, 103.0, 102.6])
        first = commands(ondo, "ready")[0]
        self.assertEqual(ondo.calls[0][0], "ready")  # at program start, before any tick
        self.assertEqual((opt(first, "--key"), "--accept-terms" in first), (f"at:{SERVICE}:setup:0", False))
        self.assertIn(("deposited", {"amount": 25.0}), fake.notes)
        opened = commands(ondo, "open")
        self.assertEqual(len(opened), 1)
        self.assertEqual([opt(opened[0], k) for k in ("--margin", "--leverage", "--take-profit-pct", "--stop-loss-pct",
                                                      "--pct-of")], ["20", "2", "5", "3", "margin"])
        self.assertEqual(commands(ondo, "close"), [])  # Aster's own target closed it
        name, values = fake.dones[-1]
        self.assertEqual((name, values["trades"]), ("closed", 1))
        self.assertAlmostEqual(values["pnl"], 1.2, places=2)  # the target at 102.5, crossed at 103
        self.assertEqual(fake.fails, [])

    def test_setup_and_the_open_run_before_any_tick(self):
        # The funding card approved starts the program: an hourly duty must not wait an hour for its first tick.
        ondo = Aster()
        run(ondo, ticks=0)
        self.assertEqual([c[0] for c in ondo.calls], ["ready", "position", "open"])

    def test_waits_for_the_entry_price_then_opens(self):
        ondo = Aster()
        fake = run(ondo, ticks=4, params={"ENTRY": "below", "ENTRY_PRICE": 97}, marks=[99.0, 98.0, 96.5, 96.5])
        self.assertEqual(len(commands(ondo, "open")), 1)
        waits = [v["price"] for n, v in fake.statuses if n == "waiting_entry"]
        self.assertEqual(waits, [100.0, 99.0, 98.0])
        self.assertEqual(ondo.positions[0]["entry"], 96.5)

    def test_above_waits_for_a_breakout(self):
        ondo = Aster()
        run(ondo, ticks=2, params={"ENTRY": "above", "ENTRY_PRICE": 110}, marks=[109.0, 111.0])
        self.assertEqual(ondo.positions[0]["entry"], 111.0)

    def test_closes_at_the_market_after_close_after_hours(self):
        ondo = Aster(positions=[{"market": "BTCUSDT", "side": "long", "size": 0.4, "entry": 100.0, "lev": 2,
                                "margin": 20, "tp": None, "sl": None}])
        state = {"opened": {"size": 0.4, "price": 100.0, "at": time.time() - 25 * 3600, "leverage": 2}, "scope": "duty"}
        fake = run(ondo, ticks=1, state=state, params={"CLOSE_AFTER_HOURS": 24}, drop=("TAKE_PROFIT_PCT", "STOP_LOSS_PCT"))
        self.assertEqual(len(commands(ondo, "close")), 1)
        self.assertNotIn("--size", commands(ondo, "close")[0])
        self.assertEqual(fake.dones[-1][0], "closed")

    def test_repeats_up_to_max_trades_each_under_its_own_key(self):
        ondo = Aster()
        fake = run(ondo, ticks=6, params={"MAX_TRADES": 2}, marks=[103.0, 100.0, 103.0, 103.0, 103.0, 103.0])
        keys = [opt(c, "--key") for c in commands(ondo, "open")]
        self.assertEqual(keys, [f"at:{SERVICE}:open:0", f"at:{SERVICE}:open:1"])
        self.assertEqual([n for n, _ in fake.notes].count("closed_one"), 1)
        name, values = fake.dones[-1]
        self.assertEqual((name, values["trades"]), ("closed", 2))
        # Aster's target closes each at the next mark, 103: +1.2 apiece, and the second is not counted twice.
        self.assertEqual((round(values["pnl"], 2), round(values["total"], 2)), (1.2, 2.4))

    def test_an_unclear_open_that_landed_is_taken_from_order_by_key_not_sent_again(self):
        ondo = Aster()

        def lost(words):
            ondo.do_open(args_of(words))
            return Result(None, None, "timed out")
        ondo.script["open"] = [lost]
        fake = run(ondo, ticks=2, marks=[100.0, 100.0])
        self.assertEqual(len(commands(ondo, "open")), 1)
        self.assertEqual(len(commands(ondo, "order")), 1)
        self.assertIn("opened", [n for n, _ in fake.notes])

    def test_an_open_refused_before_sending_keeps_its_key_for_the_next_tick(self):
        ondo = Aster(available=50)
        ondo.script["open"] = [Result(1, None, "error: not opened: the market is shut. Nothing was sent"), None]
        fake = run(ondo, ticks=1, marks=[100.0])
        keys = [opt(c, "--key") for c in commands(ondo, "open")]
        self.assertEqual(keys, [f"at:{SERVICE}:open:0", f"at:{SERVICE}:open:0"])
        self.assertEqual(commands(ondo, "order"), [])
        self.assertIn(("retrying", {}), fake.statuses)

    def test_a_deposit_that_failed_or_a_credit_that_never_came_ends_it(self):
        for step in ("deposit_failed", "short"):
            ondo = Aster(available=0)
            ondo.script["ready"] = [Result(0, {"status": step, "why": "declined", "availableUsd": 0, "needUsd": 20.04})]
            fake = run(ondo, ticks=1)
            self.assertEqual(fake.dones[-1][0], step)
            self.assertEqual(commands(ondo, "open"), [])

    def test_main_wallet_never_adds_to_a_position_it_did_not_open(self):
        ondo = Aster(scope="main", positions=[{"market": "BTCUSDT", "side": "long", "size": 1, "entry": 90.0, "lev": 1,
                                              "margin": 90, "tp": None, "sl": None}])
        fake = run(ondo, ticks=1)
        self.assertEqual(fake.dones[-1][0], "already_holding")
        self.assertEqual(commands(ondo, "open"), [])
        self.assertIn(("main_wallet", {}), fake.notes)

    def test_main_wallet_closes_only_its_own_size(self):
        ondo = Aster(scope="main", positions=[{"market": "BTCUSDT", "side": "long", "size": 1.4, "entry": 100.0,
                                              "lev": 2, "margin": 20, "tp": None, "sl": None}])
        state = {"opened": {"size": 0.4, "price": 100.0, "at": time.time() - 25 * 3600, "leverage": 2}, "scope": "main"}
        run(ondo, ticks=1, state=state, params={"CLOSE_AFTER_HOURS": 24})
        self.assertEqual(opt(commands(ondo, "close")[0], "--size"), "0.4")

    def test_a_wallet_that_does_not_sign_by_itself_ends_with_a_note(self):
        ondo = Aster()
        ondo.script["open"] = [Result(0, {"needsApproval": True, "filed": True})]
        fake = run(ondo, ticks=1)
        self.assertEqual(fake.dones[-1][0], "needs_auto")

    def test_settings_that_cannot_work_end_it_once_with_the_reason(self):
        for params, drop, words in (({}, ("TAKE_PROFIT_PCT", "STOP_LOSS_PCT"), "a way out"),
                                    ({"ENTRY": "below"}, (), "ENTRY_PRICE"),
                                    ({"ENTRY": "dip", "ENTRY_PRICE": 90}, (), "ENTRY is"),
                                    ({"MAX_TRADES": 0}, (), "MAX_TRADES")):
            fake = run(Aster(), params=params, drop=drop)
            self.assertEqual(fake.dones[-1][0], "bad_settings")
            self.assertIn(words, fake.dones[-1][1]["why"])
        fake = run(Aster(), helper=False)
        self.assertIn("aster.py", fake.dones[-1][1]["why"])
        self.assertEqual(fake.fails, [])

    def test_every_key_fits_ondos_client_order_id(self):
        ondo = Aster()
        run(ondo, ticks=6, params={"MAX_TRADES": 3}, marks=[103.0, 100.0, 103.0, 100.0, 103.0, 103.0])
        keys = [opt(c, "--key") for c in ondo.calls if "--key" in c]
        self.assertTrue(keys)
        self.assertTrue(all(len(k) + len(":deposit:9") <= 64 for k in keys), keys)

    def test_a_wallet_that_does_not_sign_by_itself_ends_at_setup(self):
        aster = Aster(available=0)
        aster.script["ready"] = [Result(0, {"status": "setup_card", "why": "not signed"})]
        fake = run(aster, ticks=2)
        self.assertEqual(fake.dones[0][0], "needs_auto")
        self.assertFalse(commands(aster, "open"))

    def test_the_recipe_names_every_note_and_status_the_program_uses(self):
        import re
        code = DUTY.read_text()
        used = set(re.findall(r'bevo\.(?:done|notify|status)\("(\w+)"', code))
        used |= {"deposit_failed", "short", "starting", "depositing", "crediting", "waiting_funds", "deposit_card",
                 "bridging", "needs_auto"}
        named = set(RECIPE["notes"]) | set(RECIPE["status"])
        self.assertEqual(sorted(used - named), [])
        self.assertEqual(sorted(set(RECIPE["params"]["properties"]) - set(re.findall(r'PARAMS\.get\("(\w+)"\)', code))), [])


if __name__ == "__main__":
    unittest.main()
