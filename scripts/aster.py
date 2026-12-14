"""Aster DEX helper for the aster-dex skill: setup, quotes, futures orders and reads.

Stdlib only. Futures only: there is no spot command, and the key Butler trades with is approved
with spot trading and withdrawal off. The Aster account belongs to the wallet in play, the
owner's own wallet in a chat or a duty's own wallet in that duty. That wallet signs through
Butler three times only: approving Butler's trading key (`setup`), and the two signatures of a
withdrawal. Every order is signed by the trading key, kept in Butler's vault (the venue
credential `aster.<wallet>`), which `vault.mjs` beside this file reads and writes.

Nothing changes at Aster on the helper's own say. `open`, `close`, `stops`, `cancel` and
`withdraw` only prepare the action and print EIP-712 typed data for the wallet to sign: an
approval card in a chat, signed at once in a duty whose wallet signs by itself. `confirm`
carries it out, and only with that wallet's signature over exactly what was prepared.

Exit 0: done, one JSON object on stdout. Exit 1: refused or unreachable, one line
`error: ...` on stderr. Exit 2: bad command line.
"""

import argparse
import datetime
import difflib
import fcntl
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aster_sign as s  # noqa: E402

API = os.environ.get("ASTER_DEX_API") or "https://fapi.asterdex.com"
CHAIN_API = os.environ.get("ASTER_DEX_CHAIN_API") or "https://chainapi.asterdex.com"
BSC_RPC = os.environ.get("ASTER_DEX_BSC_RPC") or "https://bsc-dataseed.bnbchain.org"
HOME = os.environ.get("ASTER_DEX_HOME") or os.path.join(os.path.expanduser("~"), ".aster-dex")
MARKETS_FILE = os.path.join(HOME, "markets.json")
BRACKETS_FILE = os.path.join(HOME, "brackets.json")
ORDERS_FILE = os.path.join(HOME, "orders.json")
LOCK_FILE = os.path.join(HOME, ".lock")
VAULT_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vault.mjs")
SCRATCH_DIR = "/tmp"
UA = "butler-aster-dex/1"
HTTP_TIMEOUT = 20
MARKETS_TTL = 600
ORDERS_KEEP_S = 30 * 86400

# Aster signs every API request as EIP-712 Message{msg} under `AsterSignTransaction`: chain 1666
# for a request, 56 for the wallet's approval of a trading key. A withdrawal's own `Action` is
# under the domain `Aster`, chain 56.
REQUEST_CHAIN = 1666
REGISTER_CHAIN = 56
ACTION_DOMAIN = {"name": "Aster", "version": "1", "chainId": 56, "verifyingContract": s.ZERO_ADDRESS}
ACTION_FIELDS = (("type", "string"), ("destination", "address"), ("destination Chain", "string"),
                 ("token", "string"), ("amount", "string"), ("fee", "string"), ("nonce", "uint256"),
                 ("aster chain", "string"))
BSC_CHAIN = 56
BSC_USDT = "0x55d398326f99059fF775485246999027B3197955"
# Aster credits a plain USDT transfer to this vault to the account of the wallet that sent it.
DEPOSIT_VAULT = "0x128463A60784c4D3f46c23Af3f65Ed859Ba87974"
USDT_DECIMALS = 18

# Aster takes a request's nonce (microseconds) only within about a minute of its own clock, and
# that holds for the wallet's own signatures too. A card the owner signs later is dated this far
# ahead, and the helper waits for it at most CARD_WAIT_S before it is too old to send.
NONCE_AHEAD_S = 50
CARD_WAIT_S = 100
CARD_POLL_S = 3
AGENT_DAYS = 365
RENEW_DAYS = 14

DEFAULT_SLIPPAGE_PCT = Decimal("0.5")
MAX_SLIPPAGE_PCT = Decimal("5")
BOOK_DEPTH = 100

IN_DUTY = os.environ.get("BEVO_SESSION_ID", "").startswith("agent:main:bevo:duty:")
# A duty with no wallet of its own signs as the owner's main wallet (`walletScope: "main"`).
ON_MAIN = False

# The skill's own approval card, as ondo-perps files it: bevo-server titles it
# "{VENUE} asks: {summary}". The contract is 16 zero bytes and then "Astr": no contract can be
# deployed there, and only this helper ever checks the signature.
APPROVAL_TTL = 1800
APPROVAL_CHAIN = 8453
VENUE = "asterdex.com"
APPROVAL_DOMAIN = {"name": VENUE, "version": "1", "chainId": APPROVAL_CHAIN}
APPROVAL_ADDRESS = "0x" + "0" * 32 + "41737472"
APPROVAL_TYPE = "VenueAction"
APPROVAL_ACTION_FIELDS = {
    "open": ("market", "side", "size", "leverage", "price", "stopLoss", "takeProfit"),
    "close": ("market", "size", "price"),
    "set_stops": ("market", "side", "size", "stopLoss", "takeProfit"),
    "clear_stops": ("market", "side"),
    "cancel": ("market", "orderId"),
    "cancel_orders": ("market", "count"),
}
APPROVAL_BINDING = (("key", "string"), ("detailsHash", "bytes32"), ("deadline", "uint64"))
STOP_TYPES = ("STOP_MARKET", "TAKE_PROFIT_MARKET")


class Refused(Exception):
    pass


class ApiError(Refused):
    def __init__(self, code, message, status):
        super().__init__(f"Aster refused it: {code if code is not None else status} - {message}")
        self.code = code
        self.status = status
        self.text = str(message)


NEEDS_SETUP = ("Butler has no trading key approved for this wallet's Aster account yet: run `setup` (one card for "
               "the owner). Nothing was done")
NOT_DEPOSITED = ("Aster has seen no deposit for this wallet yet, and its account opens with the first one: run "
                 "`deposit`. A deposit takes about a minute to arrive. Nothing was done")
VAULT_PENDING = ("Butler's vault is waiting to be restored from the owner's phone, so its Aster key cannot be read "
                 "yet. Nothing was done; try again once the vault is back")
KEY_REFUSED = ("Aster no longer takes Butler's trading key for this wallet (expired or removed): run `setup` for a "
               "new one (one card). Nothing was done")


# ---- files ----------------------------------------------------------------------

def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_private(path, obj):
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


class _Locked:
    def __init__(self, path=None):
        self.path = path or LOCK_FILE

    def __enter__(self):
        os.makedirs(HOME, mode=0o700, exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def _scratch(kind, obj):
    path = os.path.join(SCRATCH_DIR, f"aster-{secrets.token_hex(4)}-{kind}.json")
    with open(path, "w") as f:
        json.dump(obj, f)
    return path


# ---- Butler -----------------------------------------------------------------------

def _butler(argv, timeout=60):
    """One of Butler's own commands, answered as the last JSON object it prints."""
    try:
        res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                             env={**os.environ, "BUTLER_OUTPUT": "json"})
    except FileNotFoundError:
        raise Refused(f"this butler has no `{argv[0]}` command; nothing was done")
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"`{argv[0]}` did not answer ({e}); nothing is known from it")
    text = res.stdout or ""
    starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
    for at in reversed([i for i in starts if text.startswith("{", i)]):
        try:
            reply = json.loads(text[at:])
        except ValueError:
            continue
        if isinstance(reply, dict):
            return reply
    return {"_stderr": (res.stderr or "").strip()[-300:]}


_SIGNER = []


SIGNER_FILE = os.path.join(HOME, "signer.json")
SIGNER_TTL = 600


def _signer():
    """Which wallet signs here. A chat always signs as the owner's main wallet, so its answer is kept
    for ten minutes; a duty's is read every time, since its own wallet is bound only when it starts."""
    if not _SIGNER:
        slot = f'{os.environ.get("BEVO_SESSION_KEY") or os.environ.get("BEVO_SESSION_ID") or ""}|' \
               f'{os.environ.get("BEVO_API_URL") or ""}'
        kept = None if IN_DUTY else _read_json(SIGNER_FILE)
        if isinstance(kept, dict) and kept.get("slot") == slot and time.time() - kept.get("at", 0) < SIGNER_TTL:
            _SIGNER.append(kept["answer"])
        else:
            got = _butler(["bevo-wallet", "signer", "--json"])
            if not IN_DUTY and got.get("walletScope") == "main" and re.fullmatch(r"0x[0-9a-fA-F]{40}",
                                                                                str(got.get("signerWallet") or "")):
                _write_private(SIGNER_FILE, {"slot": slot, "at": time.time(), "answer": got})
            _SIGNER.append(got)
    return _SIGNER[0]


def _owner(value):
    """The wallet in play, which the Aster account belongs to."""
    global ON_MAIN
    if value is None or IN_DUTY:
        signer = str(_signer().get("signerWallet") or "")
        ON_MAIN = IN_DUTY and _signer().get("walletScope") == "main"
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", signer):
            raise Refused("could not read which wallet signs here from `bevo-wallet signer`; pass --owner <wallet>")
        if value and value.lower() != signer.lower():
            raise Refused(f"this duty signs with its own wallet {signer}, not {value}: leave --owner out. "
                          "Nothing was done")
        value = signer
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise Refused("--owner must be the wallet's 0x address")
    return value.lower()


def _outcome(key):
    """The signature a card filed under this key ended with; None while it waits."""
    got = _butler(["bevo-read", "request", key, "--route", "execute", "--json"])
    status = got.get("approvalStatus")
    if status in ("rejected", "failed", "expired"):
        raise Refused(f"the owner's card was {status}; nothing was signed and nothing happened")
    signature = (got.get("approvalOutcome") or {}).get("signature")
    return signature if status == "confirmed" and signature else None


def _sign_now(typed, chain_id, purpose, reading, key, wait_s=CARD_WAIT_S):
    """The wallet's signature over typed data Aster takes only within a minute or so: asked for at
    once in a duty that signs by itself, else a card this run waits for. None when it was not
    approved in time."""
    data, rows = json.dumps(typed), json.dumps(reading)
    tail = ["--data", data, "--chain-id", str(chain_id), "--purpose", purpose[:140], "--reading", rows,
            "--idempotency-key", key]
    if IN_DUTY:
        got = _butler(["bevo-wallet", "sign-typed-data", *tail, "--auto-execute"])
    else:
        got = _butler(["bevo-wallet", "sign-typed-data", *tail, "--json"])
    if got.get("status") == "signed" and got.get("signature"):
        return got["signature"]
    if got.get("status") not in ("manual_signing_required", "pending", "pending_approval"):
        why = got.get("error") or got.get("message") or got.get("_stderr") or got.get("status") or "no answer"
        raise Refused(f"the card could not be filed ({str(why)[:200]}); nothing was signed")
    deadline = time.time() + (0 if IN_DUTY else wait_s)
    while time.time() < deadline:
        time.sleep(CARD_POLL_S)
        signature = _outcome(key)
        if signature:
            return signature
    return None


_LANG = []


def _owner_lang():
    if not _LANG:
        try:
            got = _butler(["bevo-read", "me"], timeout=15)
        except Refused:
            got = {}
        user = got.get("user") if isinstance(got.get("user"), dict) else {}
        locale = str(user.get("locale") or "").lower()
        _LANG.append(next((lang for lang in SUMMARY if locale == lang or locale.startswith(lang + "-")), "en"))
    return _LANG[0]


HUB_NAME = os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) or "aster-dex"


def refresh_platforms(owner):
    """Re-read this venue into the owner's Platforms tab now, in the background. Best effort."""
    try:
        subprocess.Popen(["bevo-platforms", "sync", "--venue", HUB_NAME, "--wallet", s.checksum(owner)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        pass


# ---- the trading key, in Butler's vault ------------------------------------------

VAULT_REFUSALS = {
    "signer_missing": "this butler has no vault to keep Aster's trading key in; the skill cannot run here",
    "signer_outdated": "this butler's image keeps no venue credentials in its vault; it must be redeployed before "
                       "this skill can run",
}


def _vault(cmd, owner, *args, send=None):
    r, w = os.pipe()
    with os.fdopen(r) as answer:
        try:
            res = subprocess.run(["node", VAULT_SCRIPT, cmd, "--owner", owner, "--fd", str(w), *args],
                                 input=send or "", capture_output=True, text=True, timeout=90, pass_fds=(w,))
        except FileNotFoundError:
            raise Refused("this butler has no `node` command; Butler's vault cannot be reached")
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Refused(f"Butler's vault did not answer ({e}); nothing was done")
        finally:
            os.close(w)
        text = answer.read()
    try:
        reply = json.loads(text)
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        raise Refused(f"Butler's vault did not answer ({res.stderr.strip()[-200:] or 'no reply'}); nothing was done")
    if not reply.get("ok"):
        code = str(reply.get("code") or "no answer")
        raise Refused(VAULT_REFUSALS.get(code) or
                      f"Butler's vault could not be used ({code}: {reply.get('error')}). Nothing was done")
    return reply


_CREDS = {}


def _creds(owner):
    if owner not in _CREDS:
        got = _vault("read", owner)
        if got.get("state") == "pending":
            raise Refused(VAULT_PENDING)
        _CREDS[owner] = dict(got.get("agent") if isinstance(got.get("agent"), dict) else {})
    return _CREDS[owner]


def _save_creds(owner, **fields):
    c = _creds(owner)
    _vault("set", owner, *(["--duty"] if IN_DUTY and not ON_MAIN else []), send=json.dumps(fields))
    for name, value in fields.items():
        if value is None:
            c.pop(name, None)
        else:
            c[name] = value
    return c


def _days_left(c):
    try:
        return (int(c.get("expiresMs") or 0) / 1000 - time.time()) / 86400
    except (TypeError, ValueError):
        return 0


def _agent(owner):
    c = _creds(owner)
    if not c.get("key") or not c.get("approved"):
        raise Refused(NEEDS_SETUP)
    if _days_left(c) <= 0:
        raise Refused(KEY_REFUSED)
    return c


# ---- HTTP -----------------------------------------------------------------------

_LAST_NONCE = [0]
_NONCE_LOCK = threading.Lock()


def _nonce(ahead_s=0):
    with _NONCE_LOCK:
        n = max(int((time.time() + ahead_s) * 1_000_000), _LAST_NONCE[0] + 1)
        _LAST_NONCE[0] = n
        return n


def _together(*calls):
    """Independent reads side by side: each answer, or the Refused it raised, in order."""
    def one(call):
        try:
            return call()
        except Refused as e:
            return e
    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(one, calls))


def _ok(value):
    if isinstance(value, Refused):
        raise value
    return value


def _http(method, url, body=None, timeout=None):
    data = None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if body is not None and method != "GET":
        data = body.encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body:
        url = f"{url}?{body}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout or HTTP_TIMEOUT) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise Refused(f"cannot reach Aster ({getattr(e, 'reason', e)}); nothing is known")
    try:
        payload = json.loads(raw.decode() or "null")
    except ValueError:
        payload = raw.decode(errors="replace")[:200]
    if status >= 400 or (isinstance(payload, dict) and isinstance(payload.get("code"), int)
                         and payload["code"] < 0):
        code = payload.get("code") if isinstance(payload, dict) else None
        msg = (payload.get("msg") or payload.get("message") or payload.get("error")) if isinstance(payload, dict) \
            else payload
        raise ApiError(code, msg or f"HTTP {status}", status)
    return payload


def public(path, params=()):
    query = s.query([(k, v) for k, v in params if v is not None])
    try:
        return _http("GET", API + path, query)
    except Refused as e:
        if isinstance(e, ApiError):
            raise
        time.sleep(1)
        return _http("GET", API + path, query)


def _agent_error(e):
    text = e.text.lower()
    if e.code == -5050:
        return Refused(NOT_DEPOSITED)
    if e.code == -2015 or "no agent found" in text or (e.code == -1000 and "signature check failed" in text):
        return Refused(KEY_REFUSED)
    return e


def signed(owner, method, path, params=(), base=None):
    """A request signed by the wallet's trading key: the query string plus nonce, user and
    signer, as Message{msg}; the signature goes last."""
    c = _agent(owner)
    for attempt in (1, 2):
        pairs = [(k, v) for k, v in params if v is not None]
        pairs += [("nonce", _nonce()), ("user", s.checksum(owner)), ("signer", c["address"])]
        msg = s.query(pairs)
        sig = s.sign_digest(s.message_digest(msg, REQUEST_CHAIN), c["key"])
        try:
            return _http(method, (base or API) + path, msg + "&" + s.query([("signature", sig)]))
        except ApiError as e:
            # A nonce Aster saw as out of time, or a key a few seconds old: once more, fresh.
            if attempt == 1 and e.code == -1000 and ("timed out" in e.text.lower() or "device time" in e.text.lower()):
                time.sleep(1)
                continue
            raise _agent_error(e)
        except Refused:
            if method != "GET" or attempt == 2:
                raise
            time.sleep(1)


# ---- numbers ----------------------------------------------------------------------

def D(value, what="a number"):
    try:
        d = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        raise Refused(f"{what} is not a number: {value}")
    if not d.is_finite():
        raise Refused(f"{what} is not a number: {value}")
    return d


def _text(d):
    t = format(D(d).normalize(), "f")
    return t if "." not in t else t.rstrip("0").rstrip(".") or "0"


def _floor(value, step):
    return (D(value) / step).to_integral_value(ROUND_FLOOR) * step


def _ceil(value, step):
    return (D(value) / step).to_integral_value(ROUND_CEILING) * step


def _money(d):
    return f"${D(d).quantize(Decimal('0.01')):,}"


def _usd(d):
    try:
        return float(D(d).quantize(Decimal("0.01"))) + 0.0
    except InvalidOperation:
        raise Refused("a figure given is too large or too small to work with; nothing was done")


def _positive(text, what):
    d = D(text, what)
    if d <= 0:
        raise Refused(f"{what} must be more than zero")
    return d


# ---- markets ----------------------------------------------------------------------

def _filters(sym):
    f = {x.get("filterType"): x for x in sym.get("filters") or []}
    price, lot, market_lot = f.get("PRICE_FILTER", {}), f.get("LOT_SIZE", {}), f.get("MARKET_LOT_SIZE", {})
    pct = f.get("PERCENT_PRICE", {})
    return {"tick": price.get("tickSize") or "0.01", "step": lot.get("stepSize") or "0.001",
            "minQty": lot.get("minQty") or "0", "maxQty": lot.get("maxQty") or "0",
            "marketMaxQty": market_lot.get("maxQty") or lot.get("maxQty") or "0",
            "minNotional": (f.get("MIN_NOTIONAL") or {}).get("notional") or "0",
            "up": pct.get("multiplierUp") or "1.05", "down": pct.get("multiplierDown") or "0.95"}


def _symbols():
    """Aster's USDT-margined perpetuals, cached for ten minutes."""
    got = _read_json(MARKETS_FILE)
    if isinstance(got, dict) and time.time() - got.get("at", 0) < MARKETS_TTL and got.get("symbols"):
        return got["symbols"]
    info = public("/fapi/v3/exchangeInfo")
    rows = []
    for sym in info.get("symbols") or []:
        if sym.get("contractType") != "PERPETUAL" or sym.get("marginAsset") != "USDT":
            continue
        rows.append({"market": sym["symbol"], "base": sym.get("baseAsset"), "status": sym.get("status"),
                     **_filters(sym)})
    _write_private(MARKETS_FILE, {"at": time.time(), "symbols": rows})
    return rows


def _pair(symbol):
    wanted = re.sub(r"[^A-Z0-9]", "", str(symbol).upper())
    if wanted.endswith("PERP") and len(wanted) > 4:
        wanted = wanted[:-4]
    elif wanted.endswith("USDTP"):
        wanted = wanted[:-1]
    rows = {r["market"]: r for r in _symbols()}
    for name in (wanted, wanted + "USDT"):
        if name in rows:
            return rows[name]
    near = difflib.get_close_matches(wanted + "USDT", list(rows), n=5, cutoff=0.6)
    hint = f"; close matches: {', '.join(near)}" if near else ""
    raise Refused(f"Aster lists no USDT perpetual for {symbol}{hint}. Nothing was done")


def _brackets(owner, symbol):
    """The market's leverage brackets (signed; Aster answers them only after a deposit)."""
    got = signed(owner, "GET", "/fapi/v3/leverageBracket", [("symbol", symbol)])
    row = got[0] if isinstance(got, list) and got else got
    return sorted(row.get("brackets") or [], key=lambda b: b.get("notionalFloor") or 0)


def _bracket_for(brackets, notional):
    for b in brackets:
        if D(b.get("notionalFloor") or 0) <= notional < D(b.get("notionalCap") or 0):
            return b
    return brackets[-1] if brackets else None


def _max_leverage(owner, symbol):
    try:
        brackets = _brackets(owner, symbol)
    except Refused:
        return None, []
    return (int(brackets[0]["initialLeverage"]) if brackets else None), brackets


def _funding(premium):
    rate = D(premium.get("lastFundingRate") or 0)
    who = "longs pay shorts" if rate > 0 else "shorts pay longs" if rate < 0 else "nobody pays"
    nxt = premium.get("nextFundingTime")
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(nxt) / 1000)) if nxt else None
    return {"ratePct": _text(rate * 100), "who": who, "next": when}


def markets(search=None, owner=None):
    rows = _symbols()
    tickers = {t["symbol"]: t for t in public("/fapi/v3/ticker/24hr") or [] if isinstance(t, dict)}
    live = [r for r in rows if r["status"] == "TRADING"]
    if search:
        needle = re.sub(r"[^A-Z0-9]", "", search.upper())
        hits = [r for r in rows if needle in r["market"]]
        out = []
        for r in hits[:40]:
            t = tickers.get(r["market"], {})
            out.append({"market": r["market"], "base": r["base"], "price": t.get("lastPrice"),
                        "change24hPct": t.get("priceChangePercent"), "volume24hUsd": _usd(t.get("quoteVolume") or 0),
                        "open": r["status"] == "TRADING", "status": r["status"]})
        return {"count": len(hits), "markets": out}
    live.sort(key=lambda r: D(tickers.get(r["market"], {}).get("quoteVolume") or 0), reverse=True)
    lines = []
    for r in live[:40]:
        t = tickers.get(r["market"], {})
        lines.append(f"{r['base']} {t.get('lastPrice', '?')} ({t.get('priceChangePercent', '?')}% 24h, "
                     f"{_money(D(t.get('quoteVolume') or 0))} traded)")
    return {"count": len(live), "busiest": lines,
            "note": "The 40 busiest of the USDT perpetuals open now; `markets --search <name>` finds any other"}


def market(symbol, owner=None):
    pair = _pair(symbol)
    name = pair["market"]
    book, premium, day = (_ok(x) for x in _together(
        lambda: public("/fapi/v3/ticker/bookTicker", [("symbol", name)]),
        lambda: public("/fapi/v3/premiumIndex", [("symbol", name)]),
        lambda: public("/fapi/v3/ticker/24hr", [("symbol", name)])))
    out = {"market": name, "base": pair["base"], "open": pair["status"] == "TRADING", "price": day.get("lastPrice"),
           "bid": book.get("bidPrice"), "ask": book.get("askPrice"), "markPrice": premium.get("markPrice"),
           "indexPrice": premium.get("indexPrice"), "change24hPct": day.get("priceChangePercent"),
           "volume24hUsd": _usd(day.get("quoteVolume") or 0), "funding": _funding(premium),
           "sizeStep": pair["step"], "minSize": pair["minQty"], "priceStep": pair["tick"],
           "minOrderUsd": pair["minNotional"]}
    if pair["status"] != "TRADING":
        out["notOpenBecause"] = f"Aster has this market {pair['status']}"
    lev = None
    try:
        owner = owner or _owner(None)
        if _creds(owner).get("approved"):
            lev, _ = _max_leverage(owner, name)
    except Refused:
        pass
    out["maxLeverage"] = lev
    if lev is None:
        out["maxLeverageNote"] = ("Aster gives its leverage caps only to a funded account; `quote` checks the cap once "
                                  "it can")
    return out


# ---- setup: the wallet approves Butler's trading key ------------------------------

def key_status(owner):
    c = _creds(owner)
    if not c.get("approved"):
        return {"action": "setup", "ready": False,
                "todo": "No trading key is approved for this wallet yet: `setup`, one card the owner approves "
                        "within about 2 minutes"}
    days = _days_left(c)
    out = {"agentAddress": c.get("address"), "agentExpiresInDays": max(0, int(days))}
    if days <= 0:
        return {**out, "action": "setup", "ready": False, "todo": "The trading key has expired: `setup` for a new one"}
    try:
        acct = signed(owner, "GET", "/fapi/v3/account")
    except Refused as e:
        if str(e) == NOT_DEPOSITED:
            return {**out, "action": "deposit", "ready": False,
                    "todo": "Aster opens the account with its first deposit: `deposit`"}
        if str(e) == KEY_REFUSED:
            return {**out, "action": "setup", "ready": False, "todo": "Aster no longer takes the key: `setup`"}
        raise
    out.update({"action": "ready", "ready": True, "availableUsd": _usd(acct.get("availableBalance") or 0),
                "equityUsd": _usd(acct.get("totalMarginBalance") or 0)})
    if days < RENEW_DAYS:
        out["renewSoon"] = "The trading key expires soon: `setup --renew` replaces it (one card)"
    return out


def _register_message(fields):
    order = ["user", "nonce", "agentName", "agentAddress", "expired", "signatureChainId", "canSpotTrade",
             "canPerpTrade", "canWithdraw"]
    return "&".join(f"{k}={fields[k]}" for k in order)


def _listed(owner):
    """Whether Aster lists this wallet's trading key now (GET agent answers before a deposit too)."""
    got = signed(owner, "GET", "/fapi/v3/agent")
    mine = str(_creds(owner).get("address") or "").lower()
    return any(isinstance(r, dict) and str(r.get("agentAddress") or "").lower() == mine for r in got or [])


def setup(owner, renew=False):
    c = _creds(owner)
    if c.get("approved") and not renew and _days_left(c) > RENEW_DAYS:
        try:
            if _listed(owner):
                return {"done": True, "alreadySetUp": True, "agentAddress": c["address"],
                        "agentExpiresInDays": int(_days_left(c))}
        except Refused as e:
            if str(e) != KEY_REFUSED:
                raise
    if not c.get("key") or c.get("approved"):
        key = s.new_key()
        address = s.address_of(key)
        c = _save_creds(owner, key=key, address=address, name=f"Butler-{address[2:10].lower()}",
                        expiresMs=int((time.time() + AGENT_DAYS * 86400) * 1000), approved=False,
                        multiAssetsOff=None)
    fields = {"user": s.checksum(owner), "nonce": str(_nonce(NONCE_AHEAD_S)), "agentName": c["name"],
              "agentAddress": c["address"], "expired": str(c["expiresMs"]), "signatureChainId": str(REGISTER_CHAIN),
              "canSpotTrade": "false", "canPerpTrade": "true", "canWithdraw": "false"}
    msg = _register_message(fields)
    typed = {"domain": s.aster_domain(REGISTER_CHAIN), "types": _types("Message", s.MESSAGE_FIELDS),
             "primaryType": "Message", "message": {"msg": msg}}
    expires = time.strftime("%Y-%m-%d", time.gmtime(c["expiresMs"] / 1000))
    reading = {"Allows": "Aster futures trading only", "Cannot": "withdraw, or trade Aster spot",
               "Key": f"{c['name']} ({c['address'][:6]}…{c['address'][-4:]})", "Expires": expires,
               "Approve": "within about 2 minutes, or it lapses"}
    card_key = f"aster:setup:{c['address'][2:10].lower()}:{fields['nonce'][-8:]}"
    signature = _sign_now(typed, REGISTER_CHAIN, "Let Butler trade Aster futures for this wallet with its own key",
                          reading, card_key)
    if not signature:
        return {"done": False, "lapsed": True, "key": card_key,
                "next": "The card was not approved within about 2 minutes, and Aster takes the approval only that "
                        "fresh. Nothing happened at Aster. If the owner still wants it, run `setup` again: a new card"}
    if s.recover(s.message_digest(msg, REGISTER_CHAIN), signature).lower() != owner:
        raise Refused("that signature is not this wallet's over the key approval; nothing was sent")
    post = ["user", "nonce", "agentName", "agentAddress", "expired", "signatureChainId", "signature", "canSpotTrade",
            "canPerpTrade", "canWithdraw"]
    body = s.query([(k, signature if k == "signature" else fields[k]) for k in post])
    _http("POST", API + "/fapi/v3/registerAndApproveAgent", body)
    _save_creds(owner, approved=True)
    for _ in range(5):
        try:
            if _listed(owner):
                break
        except Refused:
            pass
        time.sleep(2)
    return {"done": True, "agentAddress": c["address"], "agentName": c["name"], "agentExpires": expires,
            "next": "Butler can trade Aster futures for this wallet. Nothing is in the account until a `deposit`"}


# ---- account ----------------------------------------------------------------------

def _position_row(p, stops=()):
    amt = D(p.get("positionAmt") or 0)
    lev = D(p.get("leverage") or 1)
    notional = abs(D(p.get("notional") or 0))
    isolated = str(p.get("marginType")).lower() == "isolated"
    margin = D(p.get("isolatedWallet") or 0) if isolated else (notional / lev if lev else notional)
    row = {"market": p["symbol"], "side": "long" if amt > 0 else "short", "size": _text(abs(amt)),
           "entryPrice": p.get("entryPrice"), "markPrice": p.get("markPrice"), "valueUsd": _usd(notional),
           "marginUsd": _usd(margin), "pnlUsd": _usd(p.get("unRealizedProfit") or 0), "leverage": int(lev),
           "marginMode": "isolated" if isolated else "cross",
           "liquidationPrice": None if D(p.get("liquidationPrice") or 0) == 0 else p.get("liquidationPrice")}
    for o in stops:
        if o["market"] == p["symbol"]:
            row["stopLoss" if o["type"] == "STOP_MARKET" else "takeProfit"] = o["trigger"]
    return row


def _position_worth(row):
    """What a position is worth to the owner: its margin plus unrealised PnL, never below zero.
    Its `valueUsd` is its size, which leverage makes larger than the money in it."""
    return max(D(row["marginUsd"]) + D(row["pnlUsd"]), Decimal(0))


def _order_row(o):
    trigger = D(o.get("stopPrice") or 0)
    kind = o.get("type") or o.get("origType")
    what = {"STOP_MARKET": "stop loss", "TAKE_PROFIT_MARKET": "take profit"}.get(kind, (kind or "").lower())
    side = str(o.get("side")).lower()
    size = "whole position" if o.get("closePosition") else _text(D(o.get("origQty") or 0))
    price = _text(trigger) if trigger else _text(D(o.get("price") or 0))
    return {"orderId": str(o.get("orderId")), "clientOrderId": o.get("clientOrderId"), "market": o.get("symbol"),
            "side": side, "type": kind, "price": None if trigger else o.get("price"),
            "trigger": _text(trigger) if trigger else None, "size": size,
            "filled": _text(D(o.get("executedQty") or 0)), "reduceOnly": bool(o.get("reduceOnly")),
            "what": f"{what} {side} {size} {o.get('symbol')} at {price}"}


def _positions(owner, symbol=None):
    rows = signed(owner, "GET", "/fapi/v3/positionRisk", [("symbol", symbol)])
    return [p for p in rows or [] if D(p.get("positionAmt") or 0) != 0]


def _open_orders(owner, symbol=None):
    return [_order_row(o) for o in signed(owner, "GET", "/fapi/v3/openOrders", [("symbol", symbol)]) or []]


def account(owner):
    st = None
    _creds(owner)
    acct, raw_orders, raw_positions = _together(lambda: signed(owner, "GET", "/fapi/v3/account"),
                                                lambda: signed(owner, "GET", "/fapi/v3/openOrders"),
                                                lambda: signed(owner, "GET", "/fapi/v3/positionRisk"))
    try:
        _ok(acct)
    except Refused as e:
        if str(e) in (NEEDS_SETUP, KEY_REFUSED):
            st = {"exists": None, "action": "setup", "todo": str(e)}
        elif str(e) == NOT_DEPOSITED:
            st = {"exists": False, "action": "deposit", "todo": str(e)}
        else:
            raise
    if st:
        return st
    orders = [_order_row(o) for o in _ok(raw_orders) or []]
    stops = [o for o in orders if o["type"] in STOP_TYPES]
    positions = [_position_row(p, stops) for p in _ok(raw_positions) or [] if D(p.get("positionAmt") or 0) != 0]
    return {"exists": True, "equityUsd": _usd(acct.get("totalMarginBalance") or 0),
            "walletUsd": _usd(acct.get("totalWalletBalance") or 0),
            "unrealizedPnlUsd": _usd(acct.get("totalUnrealizedProfit") or 0),
            "availableUsd": _usd(acct.get("availableBalance") or 0),
            "withdrawableUsd": _usd(acct.get("maxWithdrawAmount") or 0),
            "positions": positions, "orders": [o for o in orders if o["type"] not in STOP_TYPES],
            "stops": stops, "agentExpiresInDays": int(_days_left(_creds(owner)))}


def _fill_time(value):
    """Unix seconds from seconds, milliseconds or an ISO time; None when it is none of them."""
    try:
        t = float(value)
        return t / 1000 if t > 1e11 else t
    except (TypeError, ValueError):
        pass
    try:
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def position(owner, symbol, since=None):
    """One market's position: `held`, its result on the owner's own money (`pnlPctOfMargin`) and the
    price move in its favour (`movePct`); with `since` (unix seconds), the fills since then."""
    pair = _pair(symbol)
    name = pair["market"]
    _creds(owner)
    rows, orders = (_ok(x) for x in _together(lambda: _positions(owner, name), lambda: _open_orders(owner, name)))
    out = {"market": name, "held": bool(rows)}
    if rows:
        row = _position_row(rows[0], [o for o in orders if o["type"] in STOP_TYPES])
        entry, mark = D(row["entryPrice"] or 0), D(row["markPrice"] or 0)
        move = ((mark - entry) / entry * 100) if entry else Decimal(0)
        if row["side"] == "short":
            move = -move
        margin = D(row["marginUsd"])
        out.update(row)
        out.update({"movePct": float(move.quantize(Decimal("0.0001"))),
                    "pnlPctOfMargin": float((D(row["pnlUsd"]) / margin * 100).quantize(Decimal("0.0001")))
                    if margin else 0.0})
    if since is not None:
        start = _fill_time(since)
        if start is None:
            raise Refused("--since is unix seconds")
        pnl = fee = closed = Decimal(0)
        count = 0
        for t in signed(owner, "GET", "/fapi/v3/userTrades", [("symbol", name), ("startTime", int(start * 1000)),
                                                              ("limit", 1000)]) or []:
            count += 1
            pnl += D(t.get("realizedPnl") or 0)
            fee += D(t.get("commission") or 0)
            if D(t.get("realizedPnl") or 0) != 0:
                closed += D(t.get("qty") or 0)
        out["realizedSince"] = {"fills": count, "realizedPnlUsd": float(pnl), "feesUsd": float(fee),
                                "closedSize": float(closed)}
    return out


# ---- quote ------------------------------------------------------------------------

def _walk(levels, size):
    """The average price filling `size` from the book's levels, or None when it runs dry."""
    left, cost = D(size), Decimal(0)
    for price, qty in levels:
        take = min(left, D(qty))
        cost += take * D(price)
        left -= take
        if left <= 0:
            return cost / D(size)
    return None


def _bound(direction, best, slippage_pct, tick):
    if direction in ("long", "buy"):
        return _ceil(D(best) * (1 + slippage_pct / 100), D(tick))
    return _floor(D(best) * (1 - slippage_pct / 100), D(tick))


def _slippage(text):
    if text is None:
        return DEFAULT_SLIPPAGE_PCT
    pct = D(text, "--slippage")
    if not 0 < pct <= MAX_SLIPPAGE_PCT:
        raise Refused(f"--slippage is a percent above 0 and at most {MAX_SLIPPAGE_PCT}")
    return pct


def _leverage(text):
    try:
        lev = int(D(text, "--leverage"))
    except Refused:
        raise
    if lev < 1 or D(text) != lev:
        raise Refused("--leverage is a whole number, 1 or more")
    return lev


def _liquidation(direction, size, price, margin, mmr, cum):
    """Where an isolated position alone is liquidated (Aster's isolated formula, one-way mode)."""
    q, ep, side = D(size), D(price), (1 if direction == "long" else -1)
    denom = q * D(mmr) - side * q
    if denom == 0:
        return None
    lp = (D(margin) + D(cum) - side * q * ep) / denom
    return lp if lp > 0 else None


def _rates(owner, symbol):
    try:
        got = signed(owner, "GET", "/fapi/v3/commissionRate", [("symbol", symbol)])
        return D(got.get("takerCommissionRate") or 0), D(got.get("makerCommissionRate") or 0)
    except Refused:
        return None, None


def quote(owner, symbol, direction, usd, margin, size, leverage, limit, stop_loss, take_profit, slippage):
    if sum(x is not None for x in (usd, margin, size)) != 1:
        raise Refused("give exactly one of --margin (the owner's own dollars), --usd (the position's size in dollars) "
                      "or --size (in the asset)")
    pair = _pair(symbol)
    name, tick, step = pair["market"], D(pair["tick"]), D(pair["step"])
    lev = _leverage(leverage)
    slip = _slippage(slippage)
    reasons, warnings = [], []
    if pair["status"] != "TRADING":
        reasons.append(f"Aster has {name} {pair['status']}: it takes no new positions now")
    keyed = bool(_creds(owner).get("approved"))
    book, premium, acct, brackets, rates = _together(
        lambda: public("/fapi/v3/depth", [("symbol", name), ("limit", BOOK_DEPTH)]),
        lambda: public("/fapi/v3/premiumIndex", [("symbol", name)]),
        lambda: signed(owner, "GET", "/fapi/v3/account"),
        lambda: _brackets(owner, name) if keyed else [],
        lambda: _rates(owner, name) if keyed else (None, None))
    book, premium = _ok(book), _ok(premium)
    mark = D(premium.get("markPrice") or 0)
    levels = book.get("asks" if direction == "long" else "bids") or []
    if not levels:
        raise Refused(f"nobody is quoting {name} on Aster now; nothing was quoted")
    best = D(levels[0][0])
    ref = D(limit, "--limit") if limit is not None else best
    if limit is not None:
        ref = _floor(ref, tick) if direction == "long" else _ceil(ref, tick)
    if size is not None:
        qty = _floor(_positive(size, "--size"), step)
    else:
        notional = _positive(margin, "--margin") * lev if margin is not None else _positive(usd, "--usd")
        qty = _floor(notional / ref, step)
    if qty <= 0 or qty < D(pair["minQty"]):
        reasons.append(f"that is under Aster's smallest {name} order ({pair['minQty']} {pair['base']})")
    price = ref
    if limit is None and qty > 0:
        avg = _walk(levels, qty)
        if avg is None:
            reasons.append("the book is too thin to fill that now")
        else:
            price = avg
    worst = None
    if limit is None:
        worst = _bound(direction, best, slip, tick)
        cap = _floor(mark * D(pair["up"]), tick) if direction == "long" else _ceil(mark * D(pair["down"]), tick)
        if mark and ((direction == "long" and worst > cap) or (direction == "short" and worst < cap)):
            worst = cap
            warnings.append("Aster bounds orders near the mark price, so the fill limit is tighter than asked")
        if qty > D(pair["marketMaxQty"]) and D(pair["marketMaxQty"]) > 0:
            reasons.append(f"Aster takes at most {pair['marketMaxQty']} {pair['base']} in one order filled now")
    notional = qty * price
    if notional < D(pair["minNotional"]):
        shown = notional.quantize(Decimal("0.0001"), ROUND_FLOOR)
        reasons.append(f"Aster's smallest order is {_money(D(pair['minNotional']))}; this is ${shown} once the size is "
                       f"rounded down to Aster's {pair['step']} {pair['base']} step")
    margin_usd = notional / lev
    asked = (_positive(margin, "--margin") * lev if margin is not None else
             _positive(usd, "--usd") if usd is not None else None)
    if asked and qty > 0 and notional < asked * Decimal("0.98"):
        warnings.append(f"Aster trades {name} in steps of {pair['step']} {pair['base']}, so the size is rounded down "
                        f"to {_text(qty)} {pair['base']}: a {_money(notional)} position with {_money(margin_usd)} of "
                        "your money. Offer it as is; a bigger size is a new quote on their word")
    if isinstance(acct, Refused):
        reasons.append(str(acct).replace(" Nothing was done", ""))
        acct, brackets, rates = None, [], (None, None)
    brackets = [] if isinstance(brackets, Refused) else brackets
    taker, maker = (None, None) if isinstance(rates, Refused) else rates
    max_lev = int(brackets[0]["initialLeverage"]) if brackets else None
    bracket = _bracket_for(brackets, notional) if brackets else None
    if bracket and lev > int(bracket["initialLeverage"]):
        reasons.append(f"Aster allows at most {bracket['initialLeverage']}x on a {name} position this size")
    available = D(acct.get("availableBalance") or 0) if acct else None
    rate = (maker if limit is not None else taker)
    fee = notional * rate if rate is not None else None
    if available is not None and margin_usd + (fee or 0) > available:
        reasons.append(f"insufficient_margin: {_money(available)} is free at Aster, and this needs about "
                       f"{_money(margin_usd + (fee or 0))}")
    liq = None
    if bracket and qty > 0:
        liq = _liquidation(direction, qty, price, margin_usd, bracket["maintMarginRatio"], bracket.get("cum") or 0)
    if liq:
        liq = _floor(liq, tick) if direction == "long" else _ceil(liq, tick)
        move = abs(price - liq) / price * 100
        line = (f"Aster liquidates this position near ${_text(liq)}, a {move.quantize(Decimal('0.1'))}% move "
                f"against it from ${_text(price.quantize(tick))}.")
    else:
        move = None
        line = ("No liquidation price: this order is too small to place." if acct and qty <= 0 else
                "The liquidation price cannot be worked out until the account is set up and funded; "
                "`account` gives Aster's own figure once it is open.")
    stops = {}
    for kind, value in (("stop_loss", stop_loss), ("take_profit", take_profit)):
        if value is None:
            continue
        v = D(value, f"--{kind.replace('_', '-')}")
        below = (kind == "stop_loss") == (direction == "long")
        if (below and v >= price) or (not below and v <= price):
            reasons.append(f"a {kind.replace('_', ' ')} at {value} would trigger at once for a {direction}")
        if kind == "stop_loss" and liq and ((direction == "long" and v <= liq) or (direction == "short" and v >= liq)):
            warnings.append("the stop loss is past the liquidation price: Aster would liquidate first")
        pnl = (v - price) * qty * (1 if direction == "long" else -1) - (fee or 0) * 2
        stops[kind] = _text(_floor(v, tick) if below else _ceil(v, tick))
        stops["loss_at_stop_usd" if kind == "stop_loss" else "gain_at_target_usd"] = _usd(abs(pnl))
    if lev > 10:
        warnings.append(f"At {lev}x a {D(100) / lev:.1f}% move against it loses the whole margin")
    out = {"market": name, "side": direction, "size": _text(qty), "price": _text(price.quantize(tick)),
           "leverage": lev, "position_usd": _usd(notional), "margin_usd": _usd(margin_usd),
           "fee_usd": _usd(fee) if fee is not None else None, "funding": _funding(premium),
           "available_usd": _usd(available) if available is not None else None, "max_leverage": max_lev,
           "liquidation_price_est": _text(liq) if liq else None,
           "move_to_liquidation_pct": float(move.quantize(Decimal("0.1"))) if move else None,
           "liquidation_line": line, "margin_mode": "isolated", **stops, "tradeable": not reasons,
           "reasons": reasons, "warnings": warnings}
    if limit is None:
        out.update({"worst_price": _text(worst), "slippage_pct": float(slip)})
    else:
        out["limit_price"] = _text(ref)
    return out


# ---- the approval card -----------------------------------------------------------

def approval_fields(action):
    if action not in APPROVAL_ACTION_FIELDS:
        raise Refused(f"no approval card is defined for {action}; nothing was done")
    return [("action", "string"), ("summary", "string"), *((n, "string") for n in APPROVAL_ACTION_FIELDS[action]),
            *APPROVAL_BINDING]


def _types(primary, fields):
    return {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                             {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
            primary: [{"name": n, "type": t} for n, t in fields]}


def approval_digest(message):
    domain = {**APPROVAL_DOMAIN, "verifyingContract": APPROVAL_ADDRESS}
    fields = approval_fields(message["action"])
    return s.typed_digest(domain, APPROVAL_TYPE, fields, {n: message[n] for n, _ in fields})


def _opt(value):
    return "" if value is None else str(value)


def card_fields(action, args):
    """What the card shows, built from the hashed details alone: `confirm` builds them again and
    refuses on any difference."""
    if action == "open":
        if args.get("limit") is None:
            price = f"now, at worst {args['worst_price']}"
        else:
            price = f"limit {args['limit']}" + (", post-only" if args.get("post_only") else "")
        return "open", {"market": args["symbol"], "side": args["direction"], "size": args["size"],
                        "leverage": str(args["leverage"]), "price": price, "stopLoss": _opt(args.get("stop_loss")),
                        "takeProfit": _opt(args.get("take_profit"))}
    if action == "close":
        price = f"limit {args['limit']}" if args.get("limit") is not None else f"now, within {args['slippage']}%"
        return "close", {"market": args["symbol"], "size": args["size"], "price": price}
    if action == "stops":
        if args.get("clear"):
            return "clear_stops", {"market": args["symbol"], "side": args["direction"]}
        return "set_stops", {"market": args["symbol"], "side": args["direction"],
                             "size": _opt(args.get("quantity")) or "all", "stopLoss": _opt(args.get("stop_loss")),
                             "takeProfit": _opt(args.get("take_profit"))}
    if action == "cancel":
        orders = args["orders"]
        if len(orders) == 1:
            return "cancel", {"market": orders[0]["symbol"], "orderId": str(orders[0]["orderId"])}
        return "cancel_orders", {"market": args.get("market") or "all markets", "count": str(len(orders))}
    raise Refused(f"no approval card is defined for {action}; nothing was done")


# The card's title, in each language the app speaks: this skill's own reviewed strings.
SUMMARY = {
    "en": {"open": "Open {side} {size} {coin} @ {lev}x", "close": "Close {size} {coin}",
           "set_stops": "Set {triggers} on {coin} {side}", "clear_stops": "Remove SL and TP on {coin} {side}",
           "cancel": "Cancel one {coin} order", "cancel_orders": "Cancel {count} {coin} orders",
           "cancel_all": "Cancel all {count} orders", "limit": "limit {price}", "sl": "SL {price}", "tp": "TP {price}",
           "long": "long", "short": "short"},
    "ko": {"open": "{coin} {size} {side} 진입 · {lev}배", "close": "{coin} {size} 청산",
           "set_stops": "{coin} {side} {triggers} 설정", "clear_stops": "{coin} {side} 손절·익절 해제",
           "cancel": "{coin} 주문 1건 취소", "cancel_orders": "{coin} 주문 {count}건 취소",
           "cancel_all": "전체 주문 {count}건 취소", "limit": "지정가 {price}", "sl": "손절 {price}", "tp": "익절 {price}",
           "long": "롱", "short": "숏"},
    "zh": {"open": "开{side} {size} {coin} · {lev}倍", "close": "平仓 {size} {coin}",
           "set_stops": "为 {coin} {side}仓设置{triggers}", "clear_stops": "取消 {coin} {side}仓的止损和止盈",
           "cancel": "取消 1 笔 {coin} 订单", "cancel_orders": "取消 {count} 笔 {coin} 订单",
           "cancel_all": "取消全部 {count} 笔订单", "limit": "限价 {price}", "sl": "止损 {price}", "tp": "止盈 {price}",
           "long": "多", "short": "空"},
}


def _coin(market):
    m = str(market)
    return m[:-4] if m.endswith("USDT") else m


def card_summary(shown, fields, lang):
    words = SUMMARY.get(lang, SUMMARY["en"])
    coin = _coin(fields.get("market", ""))
    side = words.get(fields.get("side", ""), fields.get("side", ""))
    limit = re.match(r"limit ([0-9.]+)", fields.get("price", ""))
    sl = [words["sl"].format(price=fields["stopLoss"])] if fields.get("stopLoss") else []
    tp = [words["tp"].format(price=fields["takeProfit"])] if fields.get("takeProfit") else []
    extras = [words["limit"].format(price=limit.group(1))] if limit else []
    if shown == "open":
        base = words["open"].format(side=side, size=fields["size"], coin=coin, lev=fields["leverage"])
        extras = extras + sl + tp
    elif shown == "close":
        base = words["close"].format(size=fields["size"], coin=coin)
    elif shown == "set_stops":
        base = words["set_stops"].format(triggers=" · ".join(sl + tp), coin=coin, side=side)
    elif shown == "clear_stops":
        base = words["clear_stops"].format(coin=coin, side=side)
    elif shown == "cancel":
        base = words["cancel"].format(coin=coin)
    elif shown == "cancel_orders":
        base = (words["cancel_all"].format(count=fields["count"]) if fields["market"] == "all markets"
                else words["cancel_orders"].format(count=fields["count"], coin=coin))
    else:
        raise Refused(f"no approval card is defined for {shown}; nothing was done")
    while extras and len(" · ".join([base, *extras])) > 80:
        extras.pop()
    text = " · ".join([base, *extras])
    return text if len(text) <= 80 else text[:79] + "…"


def _file_key(key):
    if not key or not re.fullmatch(r"[A-Za-z0-9_:.\-]{1,64}", key):
        raise Refused("--key is this errand's key: 1 to 64 letters, digits, `_`, `-`, `:` or `.`")
    return re.sub(r"[^A-Za-z0-9_-]", "_", key)


def _pending_file(key):
    return os.path.join(HOME, f"pending-{_file_key(key)}-{s.keccak(key.encode()).hex()[:8]}.json")


def client_id(key, suffix=""):
    """Aster's newClientOrderId for this key (at most 36 of `.A-Za-z:/0-9_-`), a suffix kept."""
    room = 36 - len(suffix)
    if re.fullmatch(r"[.A-Za-z:/0-9_-]+", key) and len(key) <= room:
        return key + suffix
    return "k-" + s.keccak(key.encode()).hex()[:room - 2] + suffix


def prepare(owner, action, args, key, purpose, reading):
    """Nothing is sent to Aster here: writes what the owner is asked to sign and keeps the exact
    action, so `confirm` carries out only what the card showed."""
    _file_key(key)
    details = json.dumps(args, sort_keys=True, separators=(",", ":"))
    shown, fields = card_fields(action, args)
    too_long = [n for n, v in fields.items() if len(v) > 80]
    if too_long:
        raise Refused(f"the card cannot show {', '.join(too_long)} whole; nothing was prepared")
    lang = _owner_lang()
    message = {"action": shown, "summary": card_summary(shown, fields, lang), **fields, "key": key,
               "detailsHash": "0x" + s.keccak(details.encode()).hex(), "deadline": int(time.time()) + APPROVAL_TTL}
    reading = {label: value if len(value) <= 80 else value[:77] + "..." for label, value in reading.items()}
    typed = {"domain": {**APPROVAL_DOMAIN, "verifyingContract": s.checksum(APPROVAL_ADDRESS)},
             "types": _types(APPROVAL_TYPE, approval_fields(shown)), "primaryType": APPROVAL_TYPE,
             "message": {**message, "deadline": str(message["deadline"])}}
    _write_private(_pending_file(key), {**message, "owner": owner, "details": details, "do": action, "lang": lang})
    return _card_answer(action, key, owner, typed, reading, purpose, APPROVAL_CHAIN)


def _card_answer(action, key, owner, typed, reading, purpose, chain_id):
    typed_file, reading_file = _scratch("typed", typed), _scratch("reading", reading)
    return {"done": False, "needsApproval": True, "action": action, "key": key, "typedDataFile": typed_file,
            "readingFile": reading_file, "purpose": purpose[:140], "chainId": chain_id,
            "expiresInMinutes": APPROVAL_TTL // 60,
            "card": f'bevo-wallet sign-typed-data --data "$(cat {typed_file})" --chain-id {chain_id} '
                    f'--purpose {shlex.quote(purpose[:140])} --reading "$(cat {reading_file})" '
                    f"--idempotency-key {key}",
            "check": f"bevo-read request {key} --route execute",
            "confirm": f"python3 {os.path.abspath(__file__)} confirm --owner {owner} --key {key} "
                       "--signature <SIGNATURE>",
            "next": "Nothing has happened at Aster. Run `card` exactly as given. Once `check` answers confirmed, "
                    "run `confirm` with its approvalOutcome.signature in place of <SIGNATURE>"}


def confirm(owner, key, signature):
    path = _pending_file(key)
    message = _read_json(path)
    if not message:
        raise Refused("nothing is waiting for approval under this key. If it was confirmed before, `order --key` "
                      "or `account` shows what happened; nothing was done now")
    if message.get("owner") != owner or message.get("key") != key:
        raise Refused("what is waiting under this key is not this wallet's; nothing was done")
    if message.get("do") == "withdraw":
        return _confirm_withdraw(owner, key, signature, message, path)
    if int(message["deadline"]) <= time.time():
        os.remove(path)
        raise Refused("that approval is more than 30 minutes old; nothing was done. Prepare it again and file a "
                      "new card")
    details = message.get("details", "")
    bound = "0x" + s.keccak(details.encode()).hex() == message.get("detailsHash")
    try:
        signer = s.recover(approval_digest(message), signature).lower()
    except (ValueError, KeyError):
        signer = None
    if not bound or signer != owner:
        raise Refused("the signature is not this wallet's over this exact action; nothing was done")
    args = json.loads(details)
    action = message.get("do")
    try:
        shown, fields = card_fields(action, args)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        shown, fields = None, {}
    if (shown != message["action"] or any(message.get(n) != v for n, v in fields.items())
            or message.get("summary") != card_summary(shown, fields, message.get("lang", "en"))):
        raise Refused("what the card showed is not what would be done; nothing was done. Prepare it again and file "
                      "a new card")
    if action == "open":
        out = open_position(owner, key=key, place=True, **args)
    elif action == "close":
        out = close_position(owner, key=key, place=True, **args)
    elif action == "stops":
        out = set_stops(owner, key=key, place=True, **args)
    elif action == "cancel":
        out = cancel_orders(owner, args["orders"])
    else:
        raise Refused(f"unknown action {action}; nothing was done")
    os.remove(path)
    result = {"done": True, "action": action, **out}
    if action in ("open", "close", "stops"):
        try:
            rows = _positions(owner, args["symbol"])
            result["position"] = _position_row(rows[0]) if rows else None
        except Refused:
            result["position"] = "unread: run `account`"
    return result


def _hands_free(owner, prepared):
    """In a duty, the duty's own wallet signs the approval at once and the action is carried out.
    A duty whose wallet does not sign by itself leaves the card with the owner."""
    with open(prepared["typedDataFile"]) as f:
        typed = f.read()
    with open(prepared["readingFile"]) as f:
        reading = f.read()
    got = _butler(["bevo-wallet", "sign-typed-data", "--data", typed, "--chain-id", str(prepared["chainId"]),
                   "--purpose", prepared["purpose"], "--reading", reading, "--idempotency-key", prepared["key"],
                   "--auto-execute"])
    if got.get("status") == "signed" and got.get("signature"):
        return confirm(owner, prepared["key"], got["signature"])
    return {**prepared, "filed": True,
            "next": "This duty's wallet does not sign by itself, so its card is now with the owner: do not run "
                    "`card`. Say so and stop. Once `check` answers confirmed, run `confirm` with its "
                    "approvalOutcome.signature in place of <SIGNATURE>"}


# ---- orders -----------------------------------------------------------------------

def _remember(cid, symbol):
    with _Locked():
        book = _read_json(ORDERS_FILE) or {}
        now = time.time()
        book = {k: v for k, v in book.items() if isinstance(v, dict) and now - v.get("at", 0) < ORDERS_KEEP_S}
        book[cid] = {"symbol": symbol, "at": now}
        _write_private(ORDERS_FILE, book)


def _order_by_client(owner, symbol, cid):
    try:
        return signed(owner, "GET", "/fapi/v3/order", [("symbol", symbol), ("origClientOrderId", cid)])
    except ApiError as e:
        if e.code == -2013:
            return None
        raise


def _ensure_isolated(owner, symbol, lev):
    """Isolated margin at this leverage, before the first order on the market. Aster refuses
    isolated under multi-asset mode, which a new account starts in, so that goes off first."""
    notes = []
    if not _creds(owner).get("multiAssetsOff"):
        if (signed(owner, "GET", "/fapi/v3/multiAssetsMargin") or {}).get("multiAssetsMargin"):
            signed(owner, "POST", "/fapi/v3/multiAssetsMargin", [("multiAssetsMargin", "false")])
        _save_creds(owner, multiAssetsOff=True)
    risk = (signed(owner, "GET", "/fapi/v3/positionRisk", [("symbol", symbol)]) or [{}])[0]
    mode = str(risk.get("marginType") or "").lower()
    if mode != "isolated":
        try:
            signed(owner, "POST", "/fapi/v3/marginType", [("symbol", symbol), ("marginType", "ISOLATED")])
            mode = "isolated"
        except ApiError as e:
            if e.code == -4046:
                mode = "isolated"
            elif e.code in (-4047, -4048):
                notes.append(f"{symbol} stays on cross margin: Aster changes it only with no open orders or position "
                             "on the market")
            else:
                raise
    if int(D(risk.get("leverage") or 0)) != lev:
        signed(owner, "POST", "/fapi/v3/leverage", [("symbol", symbol), ("leverage", lev)])
    return mode or "cross", notes


def _fills_of(owner, symbol, order_id, since_ms):
    trades = signed(owner, "GET", "/fapi/v3/userTrades", [("symbol", symbol), ("startTime", since_ms),
                                                          ("limit", 100)]) or []
    mine = [t for t in trades if str(t.get("orderId")) == str(order_id)]
    fee = sum((D(t.get("commission") or 0) for t in mine), Decimal(0))
    pnl = sum((D(t.get("realizedPnl") or 0) for t in mine), Decimal(0))
    return _usd(fee), _usd(pnl)


ORDER_STATUS = {"NEW": "open", "PARTIALLY_FILLED": "open", "FILLED": "filled", "CANCELED": "cancelled",
                "EXPIRED": "expired", "REJECTED": "rejected"}


def _settled_row(order):
    return {"status": ORDER_STATUS.get(order.get("status"), str(order.get("status") or "").lower()),
            "filledSize": _text(D(order.get("executedQty") or 0)),
            "avgFillPrice": None if D(order.get("avgPrice") or 0) == 0 else _text(D(order["avgPrice"]))}


def _outcome_of(order):
    filled, size = D(order.get("executedQty") or 0), D(order.get("origQty") or 0)
    status = order.get("status")
    if status == "FILLED" or (size and filled >= size):
        return "filled"
    if filled > 0:
        return "partly filled" if status in ("EXPIRED", "CANCELED") else "partly filled, the rest resting"
    return "resting" if status == "NEW" else "nothing filled"


def _place_stop(owner, symbol, kind, close_side, price, cid, quantity=None):
    params = [("symbol", symbol), ("side", close_side), ("type", kind), ("stopPrice", price),
              ("workingType", "MARK_PRICE"), ("priceProtect", "TRUE"), ("newClientOrderId", cid)]
    params += [("quantity", quantity), ("reduceOnly", "true")] if quantity else [("closePosition", "true")]
    return signed(owner, "POST", "/fapi/v3/order", params)


def _reading_open(q):
    rows = {"Position": f"{_money(D(q['position_usd']))} with {_money(D(q['margin_usd']))} of your money",
            "Margin": "isolated: only this margin is at risk"}
    if q.get("liquidation_price_est"):
        rows["Liquidation"] = f"near ${q['liquidation_price_est']}"
    if q.get("fee_usd") is not None:
        rows["Aster's fee"] = f"about {_money(D(q['fee_usd']))}"
    rows["Fills"] = ("now, at most " + q["worst_price"] + ", or not at all") if q.get("worst_price") else \
        f"rests at {q['limit_price']} until filled or cancelled"
    return rows


def open_position(owner, symbol, direction, size, leverage, worst_price=None, limit=None, post_only=False,
                  stop_loss=None, take_profit=None, key=None, place=False, **_):
    pair = _pair(symbol)
    name, tick, step = pair["market"], D(pair["tick"]), D(pair["step"])
    lev = _leverage(leverage)
    qty = _positive(size, "--size")
    if qty != _floor(qty, step):
        raise Refused(f"--size must be in steps of {pair['step']} {pair['base']}; quote again")
    if (worst_price is None) == (limit is None):
        raise Refused("give --worst-price (from the quote, filled now) or --limit (rests at that price)")
    price = D(worst_price if limit is None else limit)
    if price != _floor(price, tick):
        raise Refused(f"the price must be in steps of {pair['tick']}; quote again")
    args = {"symbol": name, "direction": direction, "size": _text(qty), "leverage": lev,
            "worst_price": None if worst_price is None else _text(price), "limit": None if limit is None else _text(price),
            "post_only": bool(post_only), "stop_loss": None if stop_loss is None else _text(D(stop_loss)),
            "take_profit": None if take_profit is None else _text(D(take_profit))}
    if not place:
        q = quote(owner, name, direction, None, None, args["size"], lev, args["limit"], args["stop_loss"],
                  args["take_profit"], None)
        if not q["tradeable"]:
            raise Refused("this order is not tradeable now: " + "; ".join(q["reasons"]) + ". Nothing was prepared")
        if limit is None:
            q["worst_price"] = args["worst_price"]
        purpose = (f"You asked to open a {direction} of {args['size']} {pair['base']} on Aster at {lev}x")
        return prepare(owner, "open", args, key, purpose, _reading_open(q))
    cid = client_id(key)
    _remember(cid, name)
    existing = _order_by_client(owner, name, cid)
    if existing:
        return {"replayed": True, "order": _order_row(existing), "outcome": _outcome_of(existing),
                **_settled_row(existing), "leverage": lev}
    mode, notes = _ensure_isolated(owner, name, lev)
    side = "BUY" if direction == "long" else "SELL"
    tif = "GTX" if post_only else "GTC" if limit is not None else "IOC"
    started = int(time.time() * 1000) - 1000
    order = signed(owner, "POST", "/fapi/v3/order", [
        ("symbol", name), ("side", side), ("type", "LIMIT"), ("timeInForce", tif), ("quantity", args["size"]),
        ("price", _text(price)), ("newClientOrderId", cid), ("newOrderRespType", "RESULT")])
    if limit is None and order.get("status") == "NEW":
        time.sleep(1)
        order = _order_by_client(owner, name, cid) or order
    out = {"order": _order_row(order), "outcome": _outcome_of(order), **_settled_row(order), "leverage": lev,
           "marginMode": mode}
    if D(order.get("executedQty") or 0) > 0:
        out["feeUsd"], _ = _fills_of(owner, name, order.get("orderId"), started)
    if out["outcome"] == "nothing filled":
        out["note"] = "Nobody traded inside the agreed price; nothing moved. Quote again for a new price"
        return out
    close_side = "SELL" if side == "BUY" else "BUY"
    for kind, value, suffix in (("STOP_MARKET", args["stop_loss"], "-sl"), ("TAKE_PROFIT_MARKET", args["take_profit"], "-tp")):
        if value is None:
            continue
        try:
            _place_stop(owner, name, kind, close_side, value, client_id(key, suffix))
            out.setdefault("stopsPlaced", []).append("stop loss" if kind == "STOP_MARKET" else "take profit")
        except ApiError as e:
            notes.append(f"the {'stop loss' if kind == 'STOP_MARKET' else 'take profit'} was not placed: {e}")
    if notes:
        out["notes"] = notes
    return out


def _pct_stops(direction, base, lev, tick, stop_loss_pct, take_profit_pct, pct_of):
    """Stop and target prices from percents of the owner's own money (a price move of pct / leverage)
    or of the price, measured from the expected fill."""
    scale = Decimal(lev) if pct_of == "margin" else Decimal(1)
    sign = 1 if direction == "long" else -1
    out = {}
    if stop_loss_pct is not None:
        move = _positive(stop_loss_pct, "--stop-loss-pct") / 100 / scale
        if move >= 1:
            raise Refused("that stop is at or past zero; nothing was sent")
        price = base * (1 - sign * move)
        out["stop_loss"] = _text(_floor(price, tick) if sign > 0 else _ceil(price, tick))
    if take_profit_pct is not None:
        move = _positive(take_profit_pct, "--take-profit-pct") / 100 / scale
        if sign < 0 and move >= 1:
            raise Refused("that target is at or past zero; nothing was sent")
        price = base * (1 + sign * move)
        out["take_profit"] = _text(_floor(price, tick) if sign > 0 else _ceil(price, tick))
    return out


def open_for(owner, a):
    """`open --margin` (or `--usd`): quote and open in one step, stops as percents if given. A key
    that already placed its order answers that order, replayed, before anything is quoted."""
    if [a.margin, a.usd].count(None) != 1:
        raise Refused("give one of --margin or --usd, or --size with --worst-price")
    if (a.stop_loss_pct is not None and a.stop_loss is not None) or (
            a.take_profit_pct is not None and a.take_profit is not None):
        raise Refused("give a stop or target as a price or as a percent, not both")
    pair = _pair(a.market)
    if _creds(owner).get("approved"):
        existing = _order_by_client(owner, pair["market"], client_id(a.key))
        if existing:
            return {"done": True, "action": "open", "replayed": True, "order": _order_row(existing),
                    "outcome": _outcome_of(existing), **_settled_row(existing),
                    "note": "this key already placed this order; nothing new was sent"}
    q = quote(owner, pair["market"], a.side, a.usd, a.margin, None, a.leverage, a.limit, None, None, a.slippage)
    if not q.get("tradeable"):
        raise Refused("not opened: " + "; ".join(q.get("reasons") or ["Aster cannot take it now"]) +
                      ". Nothing was sent")
    stops = _pct_stops(a.side, D(q.get("limit_price") or q["price"]), q["leverage"], D(pair["tick"]),
                       a.stop_loss_pct, a.take_profit_pct, a.pct_of)
    stop_loss, take_profit = stops.get("stop_loss", a.stop_loss), stops.get("take_profit", a.take_profit)
    liq = q.get("liquidation_price_est")
    if stop_loss is not None and liq is not None and (
            (D(stop_loss) <= D(liq)) if a.side == "long" else (D(stop_loss) >= D(liq))):
        raise Refused(f"a stop at {stop_loss} is past the estimated liquidation price ({liq}): it would never "
                      "trigger. Nothing was sent")
    return open_position(owner, pair["market"], a.side, q["size"], q["leverage"],
                         None if a.limit is not None else q["worst_price"], q.get("limit_price"), a.post_only,
                         stop_loss, take_profit, a.key)


def _held(owner, name):
    rows = _positions(owner, name)
    if not rows:
        raise Refused(f"there is no open {name} position at Aster for this wallet; nothing was done")
    return rows[0]


def close_position(owner, symbol, size=None, slippage=None, limit=None, percent=None, key=None, place=False, **_):
    pair = _pair(symbol)
    name, tick, step = pair["market"], D(pair["tick"]), D(pair["step"])
    if place:
        existing = _order_by_client(owner, name, client_id(key))
        if existing:
            left = _positions(owner, name)
            return {"replayed": True, "order": _order_row(existing), "outcome": _outcome_of(existing),
                    **_settled_row(existing), **({"stillOpen": _text(abs(D(left[0]["positionAmt"])))} if left else {})}
    held = _held(owner, name)
    have = abs(D(held["positionAmt"]))
    direction = "long" if D(held["positionAmt"]) > 0 else "short"
    if size is not None and percent is not None:
        raise Refused("give --size or --percent, not both")
    if percent is not None:
        pct = D(percent, "--percent")
        if not 0 < pct <= 100:
            raise Refused("--percent is above 0 and at most 100")
        qty = have if pct == 100 else _floor(have * pct / 100, step)
    else:
        qty = have if size is None else _floor(_positive(size, "--size"), step)
    if qty <= 0:
        raise Refused(f"that is under Aster's smallest {name} step ({pair['step']}); nothing was done")
    if qty > have:
        raise Refused(f"the {name} position is {_text(have)}; at most that can be closed. Nothing was done")
    slip = _slippage(slippage) if limit is None else None
    args = {"symbol": name, "size": _text(qty), "slippage": None if slip is None else _text(slip),
            "limit": None if limit is None else _text(D(limit, "--limit"))}
    if not place:
        rows = {"Position": f"{direction} {_text(have)} {pair['base']}, closing {_text(qty)}",
                "Fills": (f"now, within {args['slippage']}% of the price then" if limit is None
                          else f"rests at {args['limit']} until filled")}
        purpose = f"You asked to close {_text(qty)} {pair['base']} of your Aster {direction}"
        return prepare(owner, "close", args, key, purpose, rows)
    cid = client_id(key)
    _remember(cid, name)
    qty = min(D(args["size"]), have)
    side = "SELL" if direction == "long" else "BUY"
    if limit is None:
        book = public("/fapi/v3/ticker/bookTicker", [("symbol", name)]) or {}
        best = book.get("bidPrice" if side == "SELL" else "askPrice")
        if not best or D(best) <= 0:
            raise Refused(f"nobody is quoting {name} on Aster now; nothing was sent")
        best = D(best)
        price = _bound("sell" if side == "SELL" else "buy", best, D(args["slippage"]), tick)
        tif = "IOC"
    else:
        price, tif = D(args["limit"]), "GTC"
    started = int(time.time() * 1000) - 1000
    order = signed(owner, "POST", "/fapi/v3/order", [
        ("symbol", name), ("side", side), ("type", "LIMIT"), ("timeInForce", tif), ("quantity", _text(qty)),
        ("price", _text(price)), ("reduceOnly", "true"), ("newClientOrderId", cid), ("newOrderRespType", "RESULT")])
    out = {"order": _order_row(order), "outcome": _outcome_of(order), **_settled_row(order)}
    if D(order.get("executedQty") or 0) > 0:
        out["feeUsd"], out["realizedPnlUsd"] = _fills_of(owner, name, order.get("orderId"), started)
    left = _positions(owner, name)
    if left:
        out["stillOpen"] = _text(abs(D(left[0]["positionAmt"])))
    else:
        # The stops of a position that is gone would open a new one if they triggered.
        gone = [o for o in _open_orders(owner, name) if o["type"] in STOP_TYPES]
        if gone:
            out["stopsCancelled"] = len(cancel_orders(owner, [{"symbol": name, "orderId": o["orderId"]}
                                                              for o in gone])["cancelled"])
    if out["outcome"] == "nothing filled":
        out["note"] = "Nobody traded inside the bound; nothing moved"
    return out


def set_stops(owner, symbol, stop_loss=None, take_profit=None, clear=False, quantity=None, percent=None, key=None,
              place=False, direction=None, **_):
    pair = _pair(symbol)
    name, tick, step = pair["market"], D(pair["tick"]), D(pair["step"])
    held = _held(owner, name)
    have = abs(D(held["positionAmt"]))
    side = "long" if D(held["positionAmt"]) > 0 else "short"
    if not clear and stop_loss is None and take_profit is None:
        raise Refused("give --stop-loss, --take-profit or --clear")
    if percent is not None:
        quantity = _text(_floor(have * D(percent, "--percent") / 100, step))
    if quantity is not None and not 0 < D(quantity) <= have:
        raise Refused(f"the {name} position is {_text(have)}; a stop covers at most that")
    mark = D(held.get("markPrice") or 0)
    for kind, value in (("stop loss", stop_loss), ("take profit", take_profit)):
        if value is None:
            continue
        v = D(value, kind)
        below = (kind == "stop loss") == (side == "long")
        if (below and v >= mark) or (not below and v <= mark):
            raise Refused(f"a {kind} at {value} would trigger at once: the {name} mark price is {_text(mark)}")
    args = {"symbol": name, "direction": side, "clear": bool(clear),
            "stop_loss": None if stop_loss is None else _text(_floor(D(stop_loss), tick)),
            "take_profit": None if take_profit is None else _text(_floor(D(take_profit), tick)),
            "quantity": None if quantity is None else _text(D(quantity))}
    if not place:
        rows = {"Position": f"{side} {_text(have)} {pair['base']}, mark {_text(mark)}",
                "How": "at the mark price, then closed at the market: a fast market can do worse"}
        purpose = (f"You asked to remove the stops on your Aster {pair['base']} {side}" if clear
                   else f"You asked to protect your Aster {pair['base']} {side}")
        return prepare(owner, "stops", args, key, purpose, rows)
    if direction is not None and direction != side:
        raise Refused(f"the {name} position is now a {side}, not the {direction} the card covered; nothing was done")
    existing = [o for o in _open_orders(owner, name) if o["type"] in STOP_TYPES]
    drop = [o for o in existing if args["clear"] or (o["type"] == "STOP_MARKET" and args["stop_loss"])
            or (o["type"] == "TAKE_PROFIT_MARKET" and args["take_profit"])]
    out = {"cancelled": cancel_orders(owner, [{"symbol": name, "orderId": o["orderId"]} for o in drop])["cancelled"]
           if drop else [], "placed": []}
    close_side = "SELL" if side == "long" else "BUY"
    stamp = str(int(time.time()))[-6:]
    for kind, value, suffix in (("STOP_MARKET", args["stop_loss"], "-sl"), ("TAKE_PROFIT_MARKET", args["take_profit"], "-tp")):
        if value is None or args["clear"]:
            continue
        got = _place_stop(owner, name, kind, close_side, value, client_id(key, f"-{stamp}{suffix}"), args["quantity"])
        out["placed"].append(_order_row(got))
    return out


def cancel_orders(owner, orders):
    done, gone = [], []
    for o in orders:
        try:
            signed(owner, "DELETE", "/fapi/v3/order", [("symbol", o["symbol"]), ("orderId", o["orderId"])])
            done.append(str(o["orderId"]))
        except ApiError as e:
            if e.code == -2011 or e.code == -2013:
                gone.append(str(o["orderId"]))
            else:
                raise
    out = {"cancelled": done}
    if gone:
        out["alreadyGone"] = gone
    return out


def cancel_prepare(owner, order_id=None, market=None, everything=False, key=None):
    name = _pair(market)["market"] if market else None
    live = _open_orders(owner, name)
    if not order_id:
        # A position's stops come off with `stops --clear`, never with a sweep of its orders.
        live = [o for o in live if o["type"] not in STOP_TYPES]
    if order_id:
        picked = [o for o in live if o["orderId"] == str(order_id) or o["clientOrderId"] == str(order_id)]
        if not picked:
            return {"done": True, "note": f"order {order_id} is not open at Aster (filled, cancelled or never "
                                          "placed); nothing to cancel", "orders": live}
    elif everything:
        picked = live
    elif name:
        picked = live
        if len(picked) > 1:
            return {"done": False, "choose": True, "orders": picked,
                    "next": "Several orders rest on this market: ask which, then `cancel --order-id <id>`, or "
                            "`cancel --all --market` for all of them"}
    else:
        raise Refused("give --order-id, --market or --all")
    if not picked:
        return {"done": True, "note": "no order is open there; nothing to cancel"}
    args = {"orders": [{"symbol": o["market"], "orderId": o["orderId"]} for o in picked], "market": name}
    rows = {"Orders": "; ".join(o["what"] for o in picked)[:80]}
    purpose = "You asked to take " + ("an order" if len(picked) == 1 else f"{len(picked)} orders") + " off Aster"
    return prepare(owner, "cancel", args, key, purpose, rows)


def order(owner, order_id=None, key=None, market=None):
    name = _pair(market)["market"] if market else None
    cid = client_id(key) if key else None
    if not name and cid:
        name = ((_read_json(ORDERS_FILE) or {}).get(cid) or {}).get("symbol")
    if not name:
        raise Refused("give --market as well: Aster looks orders up by market")
    params = [("symbol", name), ("orderId", order_id)] if order_id else [("symbol", name), ("origClientOrderId", cid)]
    try:
        got = signed(owner, "GET", "/fapi/v3/order", params)
    except ApiError as e:
        if e.code == -2013:
            return {"found": False, "market": name}
        raise
    return {"found": True, **_order_row(got), **_settled_row(got), "outcome": _outcome_of(got)}


def fills(owner, market=None, limit=20):
    names = [_pair(market)["market"]] if market else sorted({p["symbol"] for p in _positions(owner)} | {
        v["symbol"] for v in (_read_json(ORDERS_FILE) or {}).values() if isinstance(v, dict) and v.get("symbol")})
    rows = []
    for name in names[:10]:
        for t in signed(owner, "GET", "/fapi/v3/userTrades", [("symbol", name), ("limit", max(1, min(limit, 100)))]) or []:
            side = str(t.get("side")).lower()
            what = ("close " if D(t.get("realizedPnl") or 0) != 0 else "") + side
            rows.append({"market": name, "time": t.get("time"), "what": what, "price": t.get("price"),
                         "size": t.get("qty"), "feeUsd": _usd(t.get("commission") or 0),
                         "pnlUsd": _usd(t.get("realizedPnl") or 0), "orderId": str(t.get("orderId"))})
    rows.sort(key=lambda r: r["time"] or 0, reverse=True)
    rows = rows[:limit]
    return {"fills": rows, "summary": {"count": len(rows), "feeUsd": _usd(sum(D(r["feeUsd"]) for r in rows)),
                                        "pnlUsd": _usd(sum(D(r["pnlUsd"]) for r in rows))}}


# ---- deposit ----------------------------------------------------------------------

def _usdt_on_bsc(wallet):
    data = "0x70a08231" + "0" * 24 + wallet[2:].lower()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": BSC_USDT, "data": data}, "latest"]})
    req = urllib.request.Request(BSC_RPC, data=body.encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            got = json.loads(resp.read().decode())
        return Decimal(int(got["result"], 16)) / Decimal(10) ** USDT_DECIMALS
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        return None


def deposit(owner, amount, key):
    amt = _positive(amount, "--amount")
    units = int(amt * Decimal(10) ** USDT_DECIMALS)
    if Decimal(units) != amt * Decimal(10) ** USDT_DECIMALS:
        raise Refused("--amount has more decimals than USDT")
    have = _usdt_on_bsc(owner)
    if have is not None and have < amt:
        raise Refused(f"wallet_short: this wallet holds {_text(have)} USDT on BNB Chain, less than {_text(amt)}. Aster "
                      "takes USDT on BNB Chain only: get it there first (acp trade to this wallet's own BNB Chain "
                      "USDT, never with a --recipient), then deposit. Nothing was done")
    data = "0xa9059cbb" + "0" * 24 + DEPOSIT_VAULT[2:].lower() + units.to_bytes(32, "big").hex()
    _file_key(key)
    send = ["--chain-id", str(BSC_CHAIN), "--to", BSC_USDT, "--data", data, "--idempotency-key", key]
    out = {"amountUsdt": _text(amt), "to": DEPOSIT_VAULT, "network": "BNB Chain", "walletUsdt": None if have is None
           else _text(have), "key": key, "check": f"bevo-read request {key} --route execute",
           "arrives": "about a minute after the send confirms; then `account` shows it"}
    if IN_DUTY:
        got = _butler(["bevo-wallet", "send-transaction", *send, "--auto-execute"], timeout=180)
        return {**out, "done": got.get("status") in ("executed", "confirmed", "sent", "success"), "send": got}
    return {**out, "done": False, "needsApproval": True,
            "card": "bevo-wallet send-transaction " + " ".join(shlex.quote(x) for x in send),
            "next": "Nothing has moved yet. Run `card` exactly as given: one card sends the USDT to Aster's vault on "
                    "BNB Chain, which credits this wallet's Aster futures account about a minute later"}


# ---- ready: a duty's setup and funding --------------------------------------------

READY_FILE = os.path.join(HOME, "ready.json")
# Aster credits a deposit in about a minute; past this, a send that never arrived is said.
READY_CREDIT_WAIT_S = 30 * 60
READY_DEPOSIT_OVER = Decimal("1.02")
STATE_KEEP_S = 90 * 86400
BRIDGE_SILENT_MAX = 3
# How far a ledger row's clock may trail ours and still be this attempt's own.
LEDGER_SKEW_S = 120
# A send the wallet could not cover yet files nothing: a later try is a new key.
READY_WAIT_CODES = ("pocket_pending", "pocket_empty", "wallet_short", "INSUFFICIENT_FUNDS")


def _money_key(owner, key, kind, attempt):
    """An idempotency key for one of `ready`'s sends, unique to this wallet: Butler's ledger is the
    owner's, so two duties passing the same --key must not share a send."""
    base = re.sub(r"[^A-Za-z0-9:_.-]", "-", str(key))
    out = f"{base}:{owner[2:10]}:{kind}:{attempt}"
    return out if len(out) <= 128 else f"aster:{s.keccak((owner + base).encode()).hex()[:24]}:{kind}:{attempt}"


def _ledger_fate(key, route, since=None):
    """What became of a send under `key`, read from Butler's ledger. `stale`: executed before this
    attempt was placed, so the row is an earlier send's."""
    row = _butler(["bevo-read", "request", key, "--route", route, "--json"])
    state, card = row.get("state") or row.get("status"), row.get("approvalStatus")
    if not state:
        return "waiting"
    if state == "executed" or (state == "manual" and card == "confirmed"):
        updated = _fill_time(row.get("updatedAt")) if row.get("updatedAt") else None
        if since is not None and updated is not None and updated < float(since) - LEDGER_SKEW_S:
            return "stale"
        return "executed"
    if state == "manual" and card == "superseded" and row.get("approvalWithdrawnBy") == "pocket_top_up":
        return "again"
    if state == "refused" or (state == "manual" and card in ("rejected", "superseded", "expired", "failed")):
        return "dropped"
    if state == "manual" and card == "pending":
        return "approval"
    return "waiting"


def _placed(got):
    """A send's answer: `placed` (sent, or a card filed), `unknown` (nothing known: the same key goes
    again), `wait` (it filed nothing: the wallet lacks the money yet) or `refused`."""
    state, code = got.get("status"), got.get("code")
    if not got or set(got) == {"_stderr"} or state in ("unknown_outcome", "not_found"):
        return "unknown"
    if code in READY_WAIT_CODES:
        return "wait"
    if (got.get("executed") or got.get("asked") or got.get("ok") or got.get("txHash") or code == "IDEMPOTENT_IN_FLIGHT"
            or state in ("accepted", "executed", "manual_signing_required", "unknown", "replayed", "sent", "confirmed")
            or code == "IDEMPOTENT_UNKNOWN_OUTCOME"):
        return "placed"
    return "refused"


def _why(got, fallback):
    return str(got.get("error") or got.get("message") or got.get("_stderr") or got.get("status") or got.get("code")
               or fallback)[:200]


def _own_wallet(owner):
    """This wallet's row in `bevo-wallet list`, with its live balances; None when it is not listed."""
    got = _butler(["bevo-wallet", "list", "--fresh", "--json"])
    for w in got.get("wallets") or []:
        if str(w.get("address") or "").lower() == owner and w.get("status") != "archived":
            return w
    return None


def _usdc_on(wallet, chain_id):
    total = Decimal(0)
    for b in (wallet or {}).get("balances") or []:
        if str(b.get("symbol") or "").upper() == "USDC" and b.get("chainId") == chain_id:
            total += D(b.get("amount") or 0)
    return _floor(total, Decimal("0.01"))


def _transfer_data(amount):
    units = int(amount * Decimal(10) ** USDT_DECIMALS)
    return "0xa9059cbb" + "0" * 24 + DEPOSIT_VAULT[2:].lower() + units.to_bytes(32, "big").hex()


def ready(owner, need, deposit_amount, key):
    """The trading key approved and at least `need` dollars free at Aster, with the next missing step
    done now: the key's approval, a move of the wallet's Base USDC to its own BNB Chain USDT, the
    send of that USDT to Aster, or the wait for Aster's credit. Run on every tick; trade only on
    `status: ready`. One send per step per key: once one is placed, only reads follow."""
    need_usd = _positive(need, "--need")
    c = _creds(owner)
    if not c.get("approved") or _days_left(c) <= 1:
        got = setup(owner, renew=bool(c.get("approved")))
        if not got.get("done"):
            return {"status": "setup_card", "why": got.get("next") or "the key's approval was not signed"}
    try:
        available = D(signed(owner, "GET", "/fapi/v3/account").get("availableBalance") or 0)
    except Refused as e:
        if str(e) != NOT_DEPOSITED:
            raise
        available = Decimal(0)
    out = {"availableUsd": _usd(_floor(available, Decimal("0.01"))), "needUsd": float(need_usd)}
    slot = f"{owner}:{key}"
    with _Locked():
        book = _read_json(READY_FILE) or {}
    mine = book.get(slot) or {}

    def save():
        now = time.time()
        mine["at"] = now
        with _Locked():
            fresh = _read_json(READY_FILE) or {}
            fresh = {k: v for k, v in fresh.items() if isinstance(v, dict) and now - float(v.get("at") or 0) < STATE_KEEP_S}
            fresh[slot] = mine
            _write_private(READY_FILE, fresh)

    if time.time() - float(mine.get("at") or 0) > 86400:
        save()
    if available >= need_usd:
        if mine.get("sent") and not mine.get("refreshed"):
            mine["refreshed"] = True
            save()
            refresh_platforms(owner)
        return {"status": "ready", **out}

    sent = mine.get("sent")
    if sent:
        out["depositUsd"] = sent["amount"]
        fate = _ledger_fate(sent["key"], "execute", since=sent["at"])
        if fate in ("stale", "again"):
            mine.update(sent=None, attempt=int(mine.get("attempt") or 0) + 1)
            save()
            return {"status": "depositing" if fate == "stale" else "waiting_funds", **out}
        if fate == "approval":
            return {"status": "deposit_card", **out}
        if fate == "dropped":
            return {"status": "deposit_failed", "why": "the send to Aster was declined or failed; nothing reached it",
                    **out}
        if fate == "waiting":
            return {"status": "depositing", **out}
        if mine.get("refreshed") or available >= D(str(sent.get("before") or 0)) + D(str(sent["amount"])) * Decimal("0.95"):
            return {"status": "short", "why": "the deposit arrived, and the account is still short", **out}
        if time.time() - float(sent["at"]) > READY_CREDIT_WAIT_S:
            return {"status": "short", "why": "the deposit was sent and Aster has not credited it", **out}
        return {"status": "crediting", **out}

    amount = (_positive(deposit_amount, "--deposit") if deposit_amount is not None
              else max(_ceil((need_usd - available) * READY_DEPOSIT_OVER, Decimal("0.01")), Decimal(1)))
    attempt = int(mine.get("attempt") or 0)
    usdt = _usdt_on_bsc(owner)
    if usdt is None:
        return {"status": "depositing", "why": "BNB Chain could not be read; the next check tries again", **out}
    usdt = _floor(usdt, Decimal("0.01"))
    bridge = mine.get("bridge")
    if usdt >= min(amount, Decimal(1)) and (usdt >= amount or not bridge or
                                            _ledger_fate(bridge["key"], "trade", since=bridge["at"]) == "executed"):
        send = min(amount, usdt)
        send_key = _money_key(owner, key, "deposit", attempt)
        args = ["--chain-id", str(BSC_CHAIN), "--to", BSC_USDT, "--data", _transfer_data(send),
                "--idempotency-key", send_key]
        got = _butler(["bevo-wallet", "send-transaction", *args, *(["--auto-execute"] if IN_DUTY else [])], timeout=300)
        out["depositUsd"] = float(send)
        verdict = _placed(got)
        if verdict == "unknown":
            return {"status": "depositing", **out}
        if verdict == "wait":
            mine["attempt"] = attempt + 1
            save()
            return {"status": "waiting_funds", **out}
        if verdict == "refused":
            return {"status": "deposit_failed", "why": _why(got, "the send was refused"), **out}
        mine["sent"] = {"key": send_key, "amount": float(send), "at": time.time(), "before": float(available)}
        save()
        return {"status": "deposit_card" if got.get("status") == "manual_signing_required" else "depositing", **out}
    if bridge:
        fate = _ledger_fate(bridge["key"], "trade", since=bridge["at"])
        if fate in ("stale", "again"):
            mine.update(bridge=None, attempt=attempt + 1)
            save()
            return {"status": "bridging" if fate == "stale" else "waiting_funds", **out}
        if fate == "approval":
            return {"status": "deposit_card", **out}
        if fate == "dropped":
            return {"status": "deposit_failed", "why": "the move to BNB Chain was declined or failed", **out}
        return {"status": "bridging", **out}
    wallet = _own_wallet(owner)
    base = _usdc_on(wallet, 8453)
    if base < 1:
        return {"status": "waiting_funds", **out}
    move = min(_ceil(amount * Decimal("1.01"), Decimal("0.01")), base)
    bridge_key = _money_key(owner, key, "bridge", attempt)
    trade = ["acp", "trade", "--token-in", "usdc", "--amount-in", _text(move), "--token-out", "usdt",
             "--chain-in", "8453", "--chain-out", str(BSC_CHAIN), "--idempotency-key", bridge_key]
    if wallet and wallet.get("walletId"):
        trade += ["--wallet", str(wallet["walletId"])]
    got = _butler(trade, timeout=300)
    if not got or set(got) == {"_stderr"}:
        silent = int(mine.get("silent") or 0) + 1
        mine["silent"] = silent
        save()
        if silent >= BRIDGE_SILENT_MAX:
            return {"status": "deposit_failed", "why": "the move from Base to BNB Chain filed nothing", **out}
        return {"status": "bridging", **out}
    mine["silent"] = 0
    verdict = _placed(got)
    if verdict == "unknown":
        save()
        return {"status": "bridging", **out}
    if verdict == "wait":
        mine["attempt"] = attempt + 1
        save()
        return {"status": "waiting_funds", **out}
    if verdict == "refused":
        save()
        return {"status": "deposit_failed", "why": _why(got, "the move to BNB Chain was refused"), **out}
    mine["bridge"] = {"key": bridge_key, "amount": float(move), "at": time.time()}
    save()
    return {"status": "deposit_card" if got.get("status") == "manual_signing_required" else "bridging", **out}


# ---- withdraw ---------------------------------------------------------------------

def _withdraw_fee():
    got = _http("GET", CHAIN_API + "/aster-chain/v3/withdraw/estimateFee",
                s.query([("chainId", BSC_CHAIN), ("asset", "USDT")]))
    return D(got.get("gasCost") if isinstance(got, dict) else got, "Aster's withdrawal fee")


def withdraw(owner, amount, key):
    """`amount` None is everything: Aster's own maxWithdrawAmount, as it gives it, never rounded to
    the cent, so no dust is left. Aster takes its fee out of the amount."""
    _file_key(key)
    amt = None if amount is None else _positive(amount, "--amount")
    acct = signed(owner, "GET", "/fapi/v3/account")
    usdt = next((a for a in acct.get("assets") or [] if a.get("asset") == "USDT"), {})
    most = D(usdt.get("maxWithdrawAmount") or acct.get("maxWithdrawAmount") or 0)
    fee = _withdraw_fee()
    if amt is None:
        amt = max(most, Decimal(0))
    if amt > most:
        held = " (the rest backs open positions or orders)" if D(acct.get("totalWalletBalance") or 0) > most else ""
        raise Refused(f"at most {_text(_floor(most, Decimal('0.01')))} USDT can come out of Aster now{held}. "
                      "Nothing was done")
    if amt <= fee:
        raise Refused(f"Aster takes a {_text(fee)} USDT fee out of a withdrawal, so it must be more than that. "
                      "Nothing was done")
    amt_text = _text(amt)
    message = {"type": "Withdraw", "destination": s.checksum(owner), "destination Chain": "BSC", "token": "USDT",
               "amount": amt_text, "fee": _text(fee), "nonce": str(int(time.time() * 1000) * 1000),
               "aster chain": "Mainnet"}
    typed = {"domain": ACTION_DOMAIN, "types": _types("Action", ACTION_FIELDS), "primaryType": "Action",
             "message": message}
    _write_private(_pending_file(key), {"do": "withdraw", "owner": owner, "key": key, "action": message,
                                        "deadline": int(time.time()) + APPROVAL_TTL, "attempts": 0})
    receive = _text(amt - fee)
    reading = {"You receive": f"{receive} USDT in this wallet on BNB Chain", "Aster's fee": f"{_text(fee)} USDT",
               "Then": "a second card, to approve within about 2 minutes"}
    purpose = f"You asked to withdraw {amt_text} USDT from Aster to this wallet (card 1 of 2)"
    out = _card_answer("withdraw", key, owner, typed, reading, purpose, ACTION_DOMAIN["chainId"])
    out.update({"amountUsdt": amt_text, "feeUsdt": _text(fee), "receiveUsdt": receive,
                "next": "Nothing has happened at Aster. Run `card` exactly as given. Once `check` answers confirmed, "
                        "say a second card follows and must be approved within about 2 minutes, then run `confirm` "
                        "with its approvalOutcome.signature in place of <SIGNATURE>: it files that card and waits"})
    return out


def _confirm_withdraw(owner, key, signature, pending, path):
    if pending.get("withdrawId"):
        return {"done": True, "replayed": True, "action": "withdraw", "withdrawId": pending["withdrawId"],
                "hash": pending.get("hash")}
    if int(pending["deadline"]) <= time.time():
        os.remove(path)
        raise Refused("that approval is more than 30 minutes old; nothing was done. Prepare the withdrawal again")
    action = pending["action"]
    try:
        signer = s.recover(s.typed_digest(ACTION_DOMAIN, "Action", ACTION_FIELDS, action), signature).lower()
    except ValueError:
        signer = None
    if signer != owner:
        raise Refused("the signature is not this wallet's over this withdrawal; nothing was done")
    attempt = int(pending.get("attempts") or 0) + 1
    _write_private(path, {**pending, "attempts": attempt})
    params = [("chainId", BSC_CHAIN), ("asset", "USDT"), ("amount", action["amount"]), ("fee", action["fee"]),
              ("receiver", action["destination"]), ("userNonce", action["nonce"]), ("signatureType", "EOA"),
              ("userSignature", signature), ("nonce", _nonce(NONCE_AHEAD_S)), ("user", s.checksum(owner))]
    msg = s.query(params)
    typed = {"domain": s.aster_domain(REQUEST_CHAIN), "types": _types("Message", s.MESSAGE_FIELDS),
             "primaryType": "Message", "message": {"msg": msg}}
    receive = _text(D(action["amount"]) - D(action["fee"]))
    reading = {"Sends": f"the {action['amount']} USDT withdrawal you approved", "You receive": f"{receive} USDT on BNB Chain",
               "Approve": "within about 2 minutes, or it lapses"}
    second = _sign_now(typed, REQUEST_CHAIN, f"Send the {action['amount']} USDT withdrawal to Aster (card 2 of 2)",
                       reading, f"{key}:send:{attempt}")
    if not second:
        return {"done": False, "lapsed": True, "action": "withdraw", "key": key,
                "next": "The second card was not approved within about 2 minutes, and Aster takes it only that fresh. "
                        "Nothing moved. When the owner is ready, run the same `confirm` again (same --key and "
                        "--signature): it files a new second card and waits"}
    if s.recover(s.message_digest(msg, REQUEST_CHAIN), second).lower() != owner:
        raise Refused("the second signature is not this wallet's over the withdrawal; nothing was sent")
    got = _http("POST", CHAIN_API + "/aster-chain/v3/perp/user-withdraw", msg + "&" + s.query([("signature", second)]))
    wid, tx = str(got.get("withdrawId") or ""), got.get("hash")
    _write_private(path, {**pending, "attempts": attempt, "withdrawId": wid, "hash": tx})
    os.remove(path)
    return {"done": True, "action": "withdraw", "withdrawId": wid, "hash": tx, "amountUsdt": action["amount"],
            "receiveUsdt": receive, "network": "BNB Chain",
            "note": "Aster sends it to this wallet on BNB Chain, usually within a minute"}


# ---- command line -----------------------------------------------------------------

BALANCE_ACTIONS = ("open", "close", "cancel", "stops", "withdraw")


def main(argv):
    p = argparse.ArgumentParser(prog="aster.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("markets")
    m.add_argument("--search")
    one = sub.add_parser("market")
    one.add_argument("--market", required=True)
    for x in (m, one):
        x.add_argument("--owner", help=argparse.SUPPRESS)

    def owned(name):
        x = sub.add_parser(name)
        x.add_argument("--owner", help="the wallet in play; read from `bevo-wallet signer` when left out")
        return x

    for name in ("status", "account"):
        owned(name)
    owned("setup").add_argument("--renew", action="store_true", help="replace a key that expires soon")
    cf = owned("confirm")
    cf.add_argument("--key", required=True)
    cf.add_argument("--signature", required=True)
    q = owned("quote")
    o = owned("open")
    for x in (q, o):
        x.add_argument("--market", required=True)
        x.add_argument("--side", required=True, choices=["long", "short"])
        x.add_argument("--leverage", required=True)
        x.add_argument("--limit", help="rest at this price instead of filling now")
        x.add_argument("--stop-loss")
        x.add_argument("--take-profit")
        x.add_argument("--size", help="the position in the asset")
    q.add_argument("--usd", help="the position's size in dollars")
    q.add_argument("--margin", help="the owner's own dollars in it; the position is this times the leverage")
    q.add_argument("--slippage", help=f"percent past the best price a fill may reach; {DEFAULT_SLIPPAGE_PCT} by default")
    o.add_argument("--worst-price")
    o.add_argument("--post-only", action="store_true")
    o.add_argument("--margin", help="the owner's own dollars in it: quote and open in one step")
    o.add_argument("--usd", help="the position's size in dollars: quote and open in one step")
    o.add_argument("--slippage", help="with --margin / --usd: percent past the best price a fill may reach")
    o.add_argument("--stop-loss-pct", help="with --margin / --usd: the stop as a percent, measured as --pct-of says")
    o.add_argument("--take-profit-pct", help="with --margin / --usd: the target as a percent")
    o.add_argument("--pct-of", choices=["margin", "price"], default="margin")
    o.add_argument("--key", required=True)
    c = owned("close")
    c.add_argument("--market", required=True)
    c.add_argument("--size", help="all of it by default")
    c.add_argument("--percent", help="this share of the position (50 for half)")
    c.add_argument("--slippage")
    c.add_argument("--limit", help="rest a reduce-only close at this price instead of closing now")
    c.add_argument("--key", required=True)
    st = owned("stops")
    st.add_argument("--market", required=True)
    st.add_argument("--stop-loss")
    st.add_argument("--take-profit")
    st.add_argument("--clear", action="store_true")
    st.add_argument("--quantity", help="cover only this much of the position")
    st.add_argument("--percent", help="cover this share of the position")
    st.add_argument("--key", required=True)
    cn = owned("cancel")
    cn.add_argument("--order-id")
    cn.add_argument("--market")
    cn.add_argument("--all", action="store_true")
    cn.add_argument("--key", required=True)
    od = owned("order")
    od.add_argument("--order-id")
    od.add_argument("--key")
    od.add_argument("--market")
    fl = owned("fills")
    fl.add_argument("--market")
    fl.add_argument("--limit", type=int, default=20)
    ps = owned("position")
    ps.add_argument("--market", required=True)
    ps.add_argument("--since", help="unix seconds: add the fills since then (realizedSince)")
    rd = owned("ready")
    rd.add_argument("--need", required=True, help="dollars the next open needs free at Aster")
    rd.add_argument("--deposit", help="what to send in when short; the shortfall plus 2%% by default")
    rd.add_argument("--key", required=True, help="the duty's own key for its setup; one send per step per key")
    dp = owned("deposit")
    dp.add_argument("--amount", required=True)
    dp.add_argument("--key", required=True)
    wd = owned("withdraw")
    wd.add_argument("--amount", help="USDT")
    wd.add_argument("--all", action="store_true", help="all that can come out now; Aster's fee comes out of it")
    wd.add_argument("--key", required=True)
    a = p.parse_args(argv)

    if a.cmd == "markets":
        return markets(a.search)
    if a.cmd == "market":
        return market(a.market, a.owner.lower() if a.owner else None)
    owner = _owner(a.owner)
    out = _run(a, owner)
    if IN_DUTY and a.cmd in ("status", "ready"):
        out["walletScope"] = "main" if ON_MAIN else "duty"
    if IN_DUTY and out.get("needsApproval") and out.get("typedDataFile"):
        out = _hands_free(owner, out)
    if out.get("done") and out.get("action") in BALANCE_ACTIONS and not out.get("replayed"):
        refresh_platforms(owner)
    return out


def _run(a, owner):
    if a.cmd == "status":
        return key_status(owner)
    if a.cmd == "setup":
        return setup(owner, a.renew)
    if a.cmd == "account":
        return account(owner)
    if a.cmd == "confirm":
        return confirm(owner, a.key, a.signature)
    if a.cmd == "quote":
        return quote(owner, a.market, a.side, a.usd, a.margin, a.size, a.leverage, a.limit, a.stop_loss,
                     a.take_profit, a.slippage)
    if a.cmd == "open" and a.size is None:
        return open_for(owner, a)
    if a.cmd == "open":
        if a.margin is not None or a.usd is not None or a.stop_loss_pct is not None or a.take_profit_pct is not None:
            raise Refused("--margin, --usd and the percent stops replace --size and --worst-price; give one way")
        return open_position(owner, a.market, a.side, a.size, a.leverage, a.worst_price, a.limit, a.post_only,
                             a.stop_loss, a.take_profit, a.key)
    if a.cmd == "close":
        if a.limit is not None and a.slippage is not None:
            raise Refused("--limit rests at your price; --slippage is for closing now. Give one")
        return close_position(owner, a.market, a.size, a.slippage, a.limit, a.percent, a.key)
    if a.cmd == "stops":
        return set_stops(owner, a.market, a.stop_loss, a.take_profit, a.clear, a.quantity, a.percent, a.key)
    if a.cmd == "cancel":
        return cancel_prepare(owner, a.order_id, a.market, a.all, a.key)
    if a.cmd == "order":
        if bool(a.order_id) == bool(a.key):
            raise Refused("give exactly one of --order-id or --key")
        return order(owner, a.order_id, a.key, a.market)
    if a.cmd == "fills":
        return fills(owner, a.market, a.limit)
    if a.cmd == "position":
        return position(owner, a.market, a.since)
    if a.cmd == "ready":
        return ready(owner, a.need, a.deposit, a.key)
    if a.cmd == "deposit":
        return deposit(owner, a.amount, a.key)
    if a.cmd == "withdraw":
        if bool(a.amount) == a.all:
            raise Refused("withdraw takes exactly one of --amount <USDT> or --all")
        return withdraw(owner, a.amount, a.key)
    raise Refused(f"unknown command {a.cmd}")


def cli(argv, write=print):
    """One command's answer as one JSON object, `ok` first; a refusal is `{"ok": false, ...}` on stdout
    as well as its `error:` line on stderr, with exit 1."""
    try:
        try:
            out = main(argv)
        except ArithmeticError:
            raise Refused("a figure given is too large or too small to work with; nothing was done")
    except Refused as e:
        write(json.dumps({"ok": False, "error": {"code": "refused", "message": str(e)}}))
        sys.stderr.write(f"error: {e}\n")
        return 1
    write(json.dumps({"ok": True, **out} if isinstance(out, dict) else {"ok": True, "data": out}))
    return 0


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
