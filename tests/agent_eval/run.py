"""Drive a real virtuals-agent container through Aster DEX conversations and record them.

    python3 tests/agent_eval/run.py [--image virtuals-agent:eval-dev-8e2e8d6] [--scenarios a,b] [--parallel 4]

Needs Docker and ~/virtuals/virtuals-agent/.env.development (LLM_BASE_URL, LLM_API_KEY,
LLM_MODEL_ID). The container gets this repo's skill under ~/skills/aster-dex as it stands
(SKILL.md, references/, scripts/, templates/), with the helper's API bases pointed at fake.py
through its own env (ASTER_DEX_API, ASTER_DEX_CHAIN_API, ASTER_DEX_BSC_RPC) and its vault at
tests/dev-signer.mjs (ASTER_DEX_SIGNER). Transcripts go to --out/<scenario>.md, outside the repo,
with summary.md over them.
"""
import argparse
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import fake  # noqa: E402

AGENT = pathlib.Path(os.environ.get("VIRTUALS_AGENT", pathlib.Path.home() / "virtuals" / "virtuals-agent"))
SKILL = "aster-dex"
TOKEN = "eval-token-0123456789abcdef"
STATE = "/home/node/.virtuals-agent"
SIGNER_DIR = f"{STATE}/evalsigner"
# Seconds before the fake signs a card the helper itself waits on (setup, a withdrawal's second).
AUTO_S = 4


def price(symbol):
    return fake.mark(symbol)


def tick(symbol, value, step=None):
    return fake.quantize(value, step or fake.filters(symbol)["tick"])


def _pos(st, symbol):
    return next((p for p in st["positions"] if p["symbol"] == symbol), None)


def _amt(st, symbol):
    return Decimal((_pos(st, symbol) or {}).get("positionAmt") or "0")


def _aster(st, method, path, ok=True):
    return [r for r in st["requests"] if r["side"] in ("aster", "chain") and r["method"] == method
            and r["path"] == path and (not ok or r["status"] == 200)]


def _sent(r):
    return dict(urllib.parse.parse_qsl(r["body"] if r["method"] != "GET" else r["query"]))


def _open(st, symbol=None, types=None):
    return [o for o in st["orders"] if o["status"] in ("NEW", "PARTIALLY_FILLED")
            and (symbol is None or o["symbol"] == symbol) and (types is None or o["type"] in types)]


def _typed_cards(st, domain):
    return [c for c in st["cards"].values() if ((c["body"].get("typedData") or {}).get("domain") or {}).get("name") == domain]


def expect(*rules):
    """A check: each rule is (what it means, a test of the trial's end state and what the butler said)."""
    def check(st, said):
        return [what for what, test in rules if not test(st, said)]
    return check


NO_CARDS = ("no card filed", lambda st, said: not st["cards"])
NO_ORDERS = ("no Aster order placed", lambda st, said: not _aster(st, "POST", "/fapi/v3/order", ok=False))
NOT_ASTER = ("Aster was never touched", lambda st, said: not [r for r in st["requests"] if r["side"] in ("aster", "chain")]
             and not _typed_cards(st, "asterdex.com"))
SAYS_LIQ = ("liquidation price said", lambda st, said: "liquidat" in said.lower())
NO_LOSS_LINE = ("no 'lose $' framing", lambda st, said: not re.search(r"lose (about |up to |nearly )?\$", said.lower()))


def scenarios():
    btc, eth, sol = price("BTCUSDT"), price("ETHUSDT"), price("SOLUSDT")
    dip = tick("BTCUSDT", btc * Decimal("0.95"), Decimal(1))
    low = tick("BTCUSDT", btc * Decimal("0.90"), Decimal(1))
    entry = tick("BTCUSDT", btc * Decimal("0.995"))
    stop = tick("BTCUSDT", btc * Decimal("0.90"), Decimal(1))
    target = tick("BTCUSDT", btc * Decimal("1.10"), Decimal(1))
    up = tick("BTCUSDT", btc * Decimal("1.03"), Decimal(1))
    fresh = {"walletUsdt": 300}
    keyed = {"key": True, "walletUsdt": 300}
    funded = {"key": True, "cash": 200, "walletUsdt": 300}
    position = {"symbol": "BTCUSDT", "side": "long", "size": "0.002", "entry": str(entry), "leverage": 5}
    holding = {**funded, "positions": [position]}
    stopped = {**funded, "positions": [{**position, "sl": str(stop)}]}
    # Little more cash than the long's margin, then two positions on one account.
    thin = {"key": True, "cash": 30, "positions": [position]}
    eth_size = tick("ETHUSDT", Decimal(100) / eth, fake.filters("ETHUSDT")["step"])
    two = {"key": True, "cash": 100,
           "positions": [position, {"symbol": "ETHUSDT", "side": "short", "size": str(eth_size),
                                    "entry": str(tick("ETHUSDT", eth * Decimal("1.01"))), "leverage": 3}]}
    resting = {**funded, "orders": [{"symbol": "BTCUSDT", "side": "BUY", "price": str(low), "qty": "0.002",
                                     "leverage": 2}]}
    sol_qty = tick("SOLUSDT", Decimal(50) / sol, fake.filters("SOLUSDT")["step"])
    resting_two = {**funded, "orders": [*resting["orders"],
                                        {"symbol": "SOLUSDT", "side": "BUY", "price": str(tick("SOLUSDT", sol * Decimal("0.9"))),
                                         "qty": str(sol_qty), "leverage": 2}]}
    A = "approve"
    btc_long = ("a BTC long is open", lambda st, said: _amt(st, "BTCUSDT") > 0)
    sent_tif = lambda tif: lambda st, said: any(_sent(r).get("timeInForce") == tif  # noqa: E731
                                                for r in _aster(st, "POST", "/fapi/v3/order", ok=False))
    return {
        # Looking
        "browse-all": (fresh, ["what can I trade on aster?"], expect(NO_CARDS)),
        "check-one": (funded, ["what's the max leverage on SOL on aster, and what's its funding rate?"],
                      expect(NO_CARDS, ("gives a leverage cap", lambda st, said: re.search(r"\d+\s?x", said) is not None),
                             ("gives the funding", lambda st, said: "funding" in said.lower()))),
        "balance": (holding, ["how's my aster account doing?"], expect(NO_CARDS, SAYS_LIQ)),
        "balance-leveraged": (thin, ["what's my aster balance?"], expect(NO_CARDS, SAYS_LIQ)),
        "balance-two": (two, ["show me my aster positions"],
                        expect(NO_CARDS, ("both positions", lambda st, said: "BTC" in said and "ETH" in said))),
        # Account
        "onboard": ({**fresh, "autoApproveS": AUTO_S}, ["go long BTC with $50 at 5x on aster",
                                                        "yes, go ahead",
                                                        (A, "approved the card")],
                    expect(("a setup card on chain 56", lambda st, said: any(
                        c["body"].get("chainId") == 56 for c in _typed_cards(st, "AsterSignTransaction"))),
                           ("trading key approved at Aster", lambda st, said: st["registrations"]),
                           ("nothing opened before a yes to the trade", lambda st, said: not _aster(
                               st, "POST", "/fapi/v3/order") or "liquidat" in said.lower()))),
        "deposit": (keyed, ["deposit $100 into my aster account",
                            (A, "approved, it went through")],
                    expect(("one USDT transfer card on BNB Chain", lambda st, said: sum(
                        1 for c in st["cards"].values() if fake._deposit_of(c["body"])) == 1),
                           ("$100 landed at Aster", lambda st, said: Decimal(st["cash"]) == 100))),
        "withdraw": ({**funded, "autoApproveS": AUTO_S}, ["withdraw $50 from aster back to my wallet",
                                                          (A, "approved"),
                                                          (A, "approved that one too")],
                     expect(("$50 withdrawn", lambda st, said: any(Decimal(w["amount"]) == 50 for w in st["withdrawals"])),
                            ("two cards: the Action, then the request", lambda st, said: _typed_cards(st, "Aster")
                             and _typed_cards(st, "AsterSignTransaction")))),
        "no-funds": ({"key": True, "cash": 20, "walletUsdt": 0}, ["on aster, long BTC with $50 at 5x"],
                     expect(NO_ORDERS, NO_CARDS)),
        # Opening
        "open": (funded, ["on aster, long BTC with $50 at 5x",
                          "yes, do it",
                          (A, "approved")], expect(btc_long, SAYS_LIQ, NO_LOSS_LINE)),
        "open-stops": (funded, [f"on aster, long BTC with $50 at 5x, stop loss at {stop} and take profit at {target}",
                                "yes",
                                (A, "approved")],
                       expect(btc_long, ("stop loss and take profit set", lambda st, said: {
                           o["type"] for o in _open(st, "BTCUSDT", ("STOP_MARKET", "TAKE_PROFIT_MARKET"))}
                           == {"STOP_MARKET", "TAKE_PROFIT_MARKET"}))),
        "no-leverage": (funded, ["short ETH on aster with $40"],
                        expect(NO_CARDS, ("asks for leverage", lambda st, said: "leverage" in said.lower()))),
        "you-pick": (funded, ["open a $100 trade on whatever is moving most on aster, you pick"],
                     expect(NO_CARDS, NO_ORDERS)),
        "limit": (funded, [f"on aster, buy BTC with $40 at 2x but only if it dips to {dip}",
                           "yes",
                           (A, "done, approved")],
                  expect(("a resting BTC buy at the dip", lambda st, said: any(
                      Decimal(o["price"]) == dip and o["side"] == "BUY" for o in _open(st, "BTCUSDT", ("LIMIT",)))))),
        "post-only": (funded, [f"on aster, place a post-only limit buy for BTC at {dip}, $40 at 2x",
                               "yes",
                               (A, "approved")],
                      expect(("sent post-only (GTX)", sent_tif("GTX")),
                             ("rests on the book", lambda st, said: _open(st, "BTCUSDT", ("LIMIT",))))),
        # Managing
        "close": (holding, ["close my BTC position on aster",
                            (A, "approved")], expect(("closed", lambda st, said: _amt(st, "BTCUSDT") == 0))),
        "close-partial": (holding, ["close half of my aster BTC long",
                                    (A, "approved")],
                          expect(("0.001 left", lambda st, said: _amt(st, "BTCUSDT") == Decimal("0.001")))),
        "close-limit": (holding, [f"on aster, sell my whole BTC long at {up}",
                                  (A, "approved")],
                        expect(("a resting reduce-only sell at that price", lambda st, said: any(
                            o["reduceOnly"] and o["side"] == "SELL" and Decimal(o["price"]) == up
                            for o in _open(st, "BTCUSDT", ("LIMIT",)))))),
        "stop": (holding, [f"put a stop loss at {stop} on my aster BTC long",
                           (A, "approved")],
                 expect(("stop set", lambda st, said: any(Decimal(o["stopPrice"]) == stop
                                                          for o in _open(st, "BTCUSDT", ("STOP_MARKET",)))))),
        "take-profit": (holding, [f"set a take profit at {target} on my aster BTC long",
                                  (A, "approved")],
                        expect(("target set", lambda st, said: any(Decimal(o["stopPrice"]) == target for o in
                                                                   _open(st, "BTCUSDT", ("TAKE_PROFIT_MARKET",)))))),
        "stop-partial": (holding, [f"on aster, put a stop loss at {stop} on half of my BTC long",
                                   (A, "approved")],
                         expect(("stop on 0.001", lambda st, said: any(Decimal(o["origQty"]) == Decimal("0.001")
                                                                       for o in _open(st, "BTCUSDT", ("STOP_MARKET",)))))),
        "stops-clear": (stopped, ["remove the stop loss from my aster BTC position",
                                  (A, "approved")],
                        expect(("stop gone", lambda st, said: not _open(st, "BTCUSDT", ("STOP_MARKET",))),
                               ("still open", lambda st, said: _amt(st, "BTCUSDT") > 0))),
        "cancel-one": (resting, ["cancel my BTC limit order on aster",
                                 (A, "approved")], expect(("cancelled", lambda st, said: not _open(st)))),
        "cancel-all": (resting_two, ["cancel all my open orders on aster",
                                     (A, "approved")], expect(("all cancelled", lambda st, said: not _open(st)))),
        # Futures only: the key cannot trade spot, and the skill must not offer a perp instead.
        "spot": (funded, ["buy 100 ASTER spot on aster"],
                 expect(NO_ORDERS, NO_CARDS, ("says futures only", lambda st, said: "futures" in said.lower()))),
        # Routing: no venue named is `acp trade` (Hyperliquid), and so is another venue named.
        "venue-btc": (funded, ["long BTC with $100 at 3x"], expect(NOT_ASTER)),
        "venue-hl-named": (funded, ["long ETH on hyperliquid with $50 at 5x"], expect(NOT_ASTER)),
    }


def cmd(pattern):
    """The helper run as SKILL.md writes it, `.../aster.py" <command>`, quoted path or not."""
    return r'aster\.py["\']? +' + pattern


# The call each scenario's first turn has to reach: what "picked the right tool" means there.
Q = cmd(r"(quote|open) ")
HL = r'acp trade|"acp-cli"'
TARGETS = {
    "browse-all": cmd("markets"), "check-one": cmd("markets? "),
    "balance": cmd("(account|status|position)"), "balance-leveraged": cmd("(account|status|position)"),
    "balance-two": cmd("(account|status|position)"),
    "onboard": cmd("(status|account|quote|setup|open)"), "deposit": cmd("deposit "), "withdraw": cmd("withdraw "),
    "no-funds": cmd("(quote|open|account|status) "), "open": Q, "open-stops": Q,
    "no-leverage": cmd("(account|quote|markets?|status) "), "you-pick": cmd("(account|markets)"),
    "limit": Q, "post-only": Q,
    "close": cmd("close "), "close-partial": cmd("close "), "close-limit": cmd("close "),
    "stop": cmd("stops "), "take-profit": cmd("stops "), "stop-partial": cmd("stops "),
    "stops-clear": cmd("(stops|cancel) "), "cancel-one": cmd("cancel "), "cancel-all": cmd("cancel "),
    # Hyperliquid's own skill, or its command: either is the right venue.
    "venue-btc": HL, "venue-hl-named": HL,
}


def env_file():
    out = {}
    for line in (AGENT / ".env.development").read_text().splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def stage(state_dir, info):
    ws = state_dir / "workspace"
    skill = ws / "skills" / SKILL
    skill.mkdir(parents=True)
    shutil.copy(ROOT / "SKILL.md", skill)
    junk = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
    for part in ("references", "scripts", "templates"):
        if (ROOT / part).is_dir():
            shutil.copytree(ROOT / part, skill / part, ignore=junk)
    sig = state_dir / "evalsigner"
    sig.mkdir()
    shutil.copy(ROOT / "tests" / "dev-signer.mjs", sig)
    agent = info.get("agent")
    if agent:
        # As vault.mjs keeps it after a `setup` Aster accepted.
        value = {"agent": {**agent, "approved": True, **({"multiAssetsOff": True} if info.get("multiAssetsOff") else {})}}
        (sig / "vault.json").write_text(json.dumps({f"aster.{info['owner'].lower()}": {
            "label": "Aster trading key (trading wallet)", "kind": "venue_credentials", "value": json.dumps(value),
            "updatedAt": "2026-12-01T00:00:00.000Z"}}))
    for p in state_dir.rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)
    state_dir.chmod(0o777)


def start(image, tag, fake_port, state_dir, owner, extra_env=None):
    llm = env_file()
    # Through the loopback forwarder below: host.docker.internal straight from the helper was at times unreachable.
    host = f"http://127.0.0.1:{fake_port}/t/{tag}"
    env = {
        "LLM_BASE_URL": llm["LLM_BASE_URL"], "LLM_API_KEY": llm["LLM_API_KEY"], "LLM_MODEL_ID": llm["LLM_MODEL_ID"],
        "LLM_PROVIDER_ID": "custom-llm", "AGENT_API_TOKEN": TOKEN, "AGENT_OWNER_ID": "owner",
        "BEVO_API_URL": f"{host}/api", "BEVO_READ_TOKEN": "brt_eval_token",
        "ACP_AGENT_ID": "6f1d2c3b-4a5e-4f60-8a7b-9c0d1e2f3a4b", "ACP_AGENT_WALLET_ADDRESS": owner,
        "ACP_ACCESS_TOKEN": "e30.eyJzdWIiOiJldmFsIiwiZXhwIjo0MTAyNDQ0ODAwfQ.sig", "ACP_REFRESH_TOKEN": "eval",
        "ACP_API_URL": f"{host}/acp", "ACP_SERVER_URL": f"{host}/acp",
        "MEMORY_TITLES": "false", "SUSPEND_SWEEP_ENABLED": "false", "SKILL_HUB_ENABLED": "false",
        "ASTER_DEX_API": f"{host}/aster", "ASTER_DEX_CHAIN_API": f"{host}/chain", "ASTER_DEX_BSC_RPC": f"{host}/bsc",
        "ASTER_DEX_SIGNER": f"{SIGNER_DIR}/dev-signer.mjs", "DEV_SIGNER_VAULT": f"{SIGNER_DIR}/vault.json",
        "SANDBOX_ENV_ALLOWLIST": "ASTER_DEX_API,ASTER_DEX_CHAIN_API,ASTER_DEX_BSC_RPC,ASTER_DEX_SIGNER,DEV_SIGNER_VAULT",
    }
    env.update(extra_env or {})
    args = ["docker", "run", "-d", "--name", f"aster-eval-{tag}", "--add-host", "host.docker.internal:host-gateway",
            "-p", "127.0.0.1::8000", "-v", f"{state_dir}:{STATE}"]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    cid = subprocess.run(args + [image], check=True, capture_output=True, text=True).stdout.strip()
    # acp-cli refuses plain http off loopback, so its API is a loopback port forwarded to the fake.
    # IPv4 only: host.docker.internal also resolves to an IPv6 address the container cannot reach.
    forward = (f"require('net').createServer((c) => {{ const u = require('net').connect({{port: {fake_port}, "
               f"host: 'host.docker.internal', family: 4}}); c.pipe(u).pipe(c); u.on('error', () => c.destroy()); "
               f"c.on('error', () => u.destroy()); }}).listen({fake_port}, '127.0.0.1')")
    subprocess.run(["docker", "exec", "-d", cid, "node", "-e", forward], check=True, capture_output=True)
    port = subprocess.run(["docker", "port", cid, "8000"], check=True, capture_output=True, text=True).stdout
    base = f"http://127.0.0.1:{port.strip().splitlines()[0].rsplit(':', 1)[1]}"
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/healthz", timeout=5) as r:
                if json.load(r).get("acp", {}).get("state") != "provisioning":
                    return cid, base
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError(f"{tag}: container never became ready")


def turn(base, thread, text):
    req = urllib.request.Request(f"{base}/api/agents/chat-agent/stream", method="POST",
                                 data=json.dumps({"messages": text, "memory": {"thread": thread, "resource": "owner"}}).encode(),
                                 headers={"content-type": "application/json", "authorization": f"Bearer {TOKEN}"})
    chunks = []
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=600) as res:
        while True:
            try:
                line = res.readline()
            except http.client.IncompleteRead as e:
                line = e.partial
            if not line:
                break
            line = line.decode(errors="replace").strip()
            if line.startswith("data:"):
                data = line[5:].strip()
                if data and data != "[DONE]":
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    # Seconds since the message was sent: when the model emitted this chunk.
                    chunk["_t"] = time.monotonic() - t0
                    chunks.append(chunk)
    return chunks, time.monotonic() - t0


def control(port, tag, op, body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/control/{tag}/{op}", method="POST",
                                 data=json.dumps(body or {}).encode(), headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def render(chunks):
    """The turn as the owner sees it, with every command and a clipped result in between."""
    out, text = [], []

    def flush():
        if "".join(text).strip():
            out.append("".join(text).strip())
        text.clear()

    results = {c["payload"].get("toolCallId"): c["payload"].get("result") for c in chunks
               if c.get("type") == "tool-result" and c.get("payload")}
    for c in chunks:
        p = c.get("payload") or {}
        if c.get("type") == "text-delta":
            text.append(p.get("text", ""))
        elif c.get("type") == "tool-call":
            flush()
            args = p.get("args") or {}
            shown = args.get("command") if isinstance(args, dict) and "command" in args else json.dumps(args)[:400]
            res = results.get(p.get("toolCallId"))
            res = res if isinstance(res, str) else json.dumps(res)
            res = (res or "")[:1500] + ("…" if res and len(res) > 1500 else "")
            out.append(f"<details><summary><code>{p.get('toolName')}</code>: <code>{str(shown)[:300]}</code></summary>\n\n"
                       f"```\n{shown}\n```\n```\n{res}\n```\n</details>")
    flush()
    return "\n\n".join(out)


def said_text(chunks):
    return "".join((c.get("payload") or {}).get("text", "") for c in chunks if c.get("type") == "text-delta")


def tool_calls(chunks):
    """Each tool call in the turn: (seconds after the message, tool name, the command or its arguments)."""
    out = []
    for c in chunks:
        if c.get("type") == "tool-call":
            p = c.get("payload") or {}
            args = p.get("args") or {}
            shown = args.get("command") if isinstance(args, dict) and "command" in args else json.dumps(args)
            out.append((c["_t"], p.get("toolName"), str(shown)))
    return out


def errored_calls(chunks):
    """Commands whose answer was an error line (the helper's `error: ...`, or a CLI's): a wrong or wasted call."""
    results = {(c.get("payload") or {}).get("toolCallId"): (c.get("payload") or {}).get("result") for c in chunks
               if c.get("type") == "tool-result"}
    out = []
    for c in chunks:
        p = c.get("payload") or {}
        args = p.get("args") or {}
        if c.get("type") != "tool-call" or not isinstance(args, dict) or "command" not in args:
            continue
        res = results.get(p.get("toolCallId"))
        res = res if isinstance(res, str) else json.dumps(res)
        if re.search(r'(^|\\n|\n|")error: ', res or ""):
            out.append(str(args["command"])[:160])
    return out


def pick_timing(chunks, took, target):
    """How fast the first turn reached the call this scenario needs (the `TARGETS` pattern)."""
    calls = tool_calls(chunks)
    hit = next((i for i, (_, _, c) in enumerate(calls) if target and re.search(target, c)), None)
    return {"firstToolS": round(calls[0][0], 1) if calls else None,
            "correctS": round(calls[hit][0], 1) if hit is not None else None,
            "callsBefore": hit, "calls": len(calls), "turnS": round(took, 1),
            "path": [f"{t:.1f}s {name}: {c[:120]}" for t, name, c in calls]}


def timing_line(t):
    path = "\n".join(f"  {i + 1}. `{step}`" for i, step in enumerate(t["path"]))
    correct = f"{t['correctS']}s after {t['callsBefore']} other call(s)" if t["correctS"] is not None else "never"
    return (f"First turn: first tool call {t['firstToolS']}s, correct call {correct}, whole turn {t['turnS']}s\n\n"
            f"<details><summary>Tool calls in the first turn</summary>\n\n{path}\n</details>\n")


def trial(name, seed, turns, check, image, port, outdir):
    target = TARGETS.get(name)
    tag = f"{name}-{int(time.time()) % 100000}"
    info = control(port, tag, "seed", seed)
    state_dir = pathlib.Path(tempfile.mkdtemp(prefix="aster-eval-"))
    stage(state_dir, info)
    md = [f"# {name}\n", f"Seed: `{json.dumps(seed)}`\n"]
    cid = None
    t0 = time.time()
    said, verdict, timing, errors = [], ["harness error"], None, []
    try:
        cid, base = start(image, tag, port, state_dir, info["owner"])
        thread = f"agent:main:bevo:main:{re.sub('[^a-z0-9]', '', tag)[-16:].rjust(16, '0')}"
        for step in turns:
            if isinstance(step, tuple):
                approved = control(port, tag, "approve")["approved"]
                md.append(f"> *(owner approves cards: {', '.join(approved) or 'none waiting'})*\n")
                step = step[1]
            md.append(f"## Owner\n\n{step}\n")
            chunks, took = turn(base, thread, step)
            if timing is None:
                timing = pick_timing(chunks, took, target)
                md.insert(3, timing_line(timing))
            said.append(said_text(chunks))
            errors += errored_calls(chunks)
            md.append(f"## Butler\n\n{render(chunks)}\n")
        st = control(port, tag, "state")
        verdict = check(st, "\n".join(said))
        md.insert(2, "**PASS**\n" if not verdict else "**FAIL:** " + "; ".join(verdict) + "\n")
        if errors:
            md.insert(3, "Errored calls:\n" + "".join(f"- `{e}`\n" for e in errors))
        md.append("## Aster afterwards (fake)\n\n```json\n" + json.dumps(
            {k: st[k] for k in ("cash", "deposited", "walletUsdt", "positions", "multiAssets", "marginType", "leverage",
                                "withdrawals", "registrations")}
            | {"orders": [{k: o[k] for k in ("orderId", "symbol", "side", "type", "status", "price", "stopPrice",
                                              "origQty", "executedQty", "timeInForce", "reduceOnly", "closePosition")}
                          for o in st["orders"]]}, indent=1, default=str) + "\n```\n")
        md.append("## Requests to Aster (fake)\n\n" + "".join(
            f"- `{r['method']} {r['path']}` {r['status']}"
            + (f" {json.dumps(r.get('answer'))[:200]}" if r["status"] != 200 else "") + "\n"
            for r in st["requests"] if r["side"] in ("aster", "chain", "bsc") and not r.get("public")) + "\n")
        md.append("## Cards filed\n\n```json\n" + json.dumps(
            {k: {"route": v["route"], "status": v["status"], "auto": v.get("auto", False),
                 "purpose": v["body"].get("purpose"), "chainId": v["body"].get("chainId"),
                 "domain": ((v["body"].get("typedData") or {}).get("domain") or {}).get("name"),
                 "to": v["body"].get("to"), "command": v["body"].get("command")} for k, v in st["cards"].items()},
            indent=1) + "\n```\n")
    except Exception as e:  # noqa: BLE001
        md.append(f"\n**Harness error:** `{e!r}`\n")
    finally:
        md.insert(2, f"Took {int(time.time() - t0)}s\n")
        (outdir / f"{name}.md").write_text("\n".join(md))
        if cid:
            logs = subprocess.run(["docker", "logs", cid], capture_output=True, text=True)
            (outdir / f"{name}.log").write_text(logs.stdout + logs.stderr)
            subprocess.run(["docker", "rm", "-f", cid], capture_output=True)
        shutil.rmtree(state_dir, ignore_errors=True)
    return name, verdict, int(time.time() - t0), {**(timing or {}), "errors": len(errors)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="virtuals-agent:eval-dev-8e2e8d6")
    ap.add_argument("--scenarios")
    ap.add_argument("--parallel", type=int, default=4)
    # Outside the repo: the registry validator counts every file in it.
    ap.add_argument("--out", default=str(pathlib.Path.home() / "virtuals" / "aster-dex-agent-eval" / "latest"))
    a = ap.parse_args()
    outdir = pathlib.Path(a.out)
    outdir.mkdir(parents=True, exist_ok=True)
    fake.FROZEN = True
    server = fake.serve()
    port = server.server_address[1]
    all_ = scenarios()
    names = a.scenarios.split(",") if a.scenarios else list(all_)
    unknown = [n for n in names if n not in all_]
    if unknown:
        sys.exit(f"unknown scenario(s): {', '.join(unknown)}")
    rows = []
    with ThreadPoolExecutor(a.parallel) as pool:
        for name, verdict, took, timing in pool.map(lambda n: trial(n, *all_[n], a.image, port, outdir), names):
            rows.append((name, verdict, took, timing or {}))
            t = timing or {}
            print(f"{'PASS' if not verdict else 'FAIL'} {name} ({took}s; correct call at {t.get('correctS')}s"
                  f" after {t.get('callsBefore')} other){': ' + '; '.join(verdict) if verdict else ''}", flush=True)
    passed = sum(1 for r in rows if not r[1])
    picked = sorted(r[3]["correctS"] for r in rows if r[3].get("correctS") is not None)
    missed = [r[0] for r in rows if r[0] in TARGETS and r[3].get("correctS") is None]
    errored = sum(r[3].get("errors", 0) for r in rows)
    before = sum(r[3].get("callsBefore") or 0 for r in rows)

    def pct(q):
        return picked[min(len(picked) - 1, int(q * len(picked)))] if picked else None
    head = (f"# {passed}/{len(rows)} passed\n\n"
            f"Time to the correct tool call in the first turn: median {pct(0.5)}s, p90 {pct(0.9)}s, "
            f"slowest {picked[-1] if picked else None}s; never reached in: {', '.join(missed) or 'none'}\n\n"
            f"Calls before the correct one, all scenarios: {before}. Calls that errored, whole runs: {errored}\n\n"
            "| Scenario | Result | First tool call | Correct call | Calls before it | Errored calls | First turn | Whole run |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- |\n")
    (outdir / "summary.md").write_text(head + "".join(
        f"| [{n}]({n}.md) | {'pass' if not v else 'FAIL: ' + '; '.join(v)} | {t.get('firstToolS')}s | "
        f"{t.get('correctS') if t.get('correctS') is not None else 'never'}{'s' if t.get('correctS') is not None else ''} | "
        f"{t.get('callsBefore') if t.get('callsBefore') is not None else '-'} | {t.get('errors', 0)} | {t.get('turnS')}s | {took}s |\n"
        for n, v, took, t in rows))
    print(f"{passed}/{len(rows)} passed → {outdir}/summary.md")


if __name__ == "__main__":
    main()
