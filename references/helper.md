# The Aster helper

`scripts/aster.py`, installed with this skill and run where it is. Stdlib only. It holds no wallet
key: the wallet signs through Butler. `scripts/aster_sign.py` beside it signs Aster's requests with that
key (keccak, secp256k1, EIP-712), and `scripts/vault.mjs` keeps the key in Butler's vault; the helper runs it itself, never run it by hand. A copy anywhere else in the
workspace is an older or edited one: never run it.

It prints one JSON object on stdout, `ok` first. Exit `0`: done. Exit `1`: refused or
unreachable, with `{"ok": false, ...}` and a one-line `error: ...` on stderr written for the owner.
Exit `2`: the command line was wrong.

## Commands

| Command | Does |
| --- | --- |
| `markets [--search <name>]` | the 40 busiest USDT perpetuals open now (`busiest`), or every match with `price`, `change24hPct`, `volume24hUsd`, `open` |
| `market --market <M>` | one market: `price`, `bid`, `ask`, `markPrice`, `funding` (`ratePct`, `who`, `next`), `maxLeverage` (once the account is funded; else `maxLeverageNote`), size and price steps, `minOrderUsd`, `notOpenBecause` |
| `status` | `action`: `setup`, `deposit` or `ready`, with `todo` |
| `setup [--renew]` | the wallet approves Butler's trading key: files the card and waits up to 100 s (`references/setup.md`) |
| `account` | balance, positions, orders and stops (`references/account.md`) |
| `quote` | every check an open makes, placing nothing (below) |
| `open` | prepares an order: now within `--worst-price`, or resting at `--limit` (`--post-only`). With `--margin`/`--usd` (a duty) it quotes and opens in one step, with `--stop-loss-pct`/`--take-profit-pct` |
| `close` | prepares a reduce-only order against the position: all, `--size` or `--percent`; now within `--slippage` (0.5%) or resting at `--limit` |
| `stops` | prepares setting `--stop-loss` / `--take-profit` on the position, or `--clear` |
| `cancel` | prepares taking `--order-id`, a `--market`'s order, or `--all` off the book |
| `confirm --key --signature` | carries out what the key prepared, given the owner's signature from its card |
| `order --key \| --order-id [--market]` | one order: `found`, `status` (`open`, `filled`, `cancelled`, `expired`), `filledSize`, `avgFillPrice` |
| `position --market [--since]` | one market's position (`held`, `pnlPctOfMargin`, `movePct`); with `--since`, `realizedSince` |
| `fills [--market] [--limit]` | the newest fills with `feeUsd` and `pnlUsd` |
| `deposit --amount --key` | the card that sends USDT on BNB Chain to Aster's vault |
| `withdraw --amount\|--all --key` | prepares the first of a withdrawal's two cards; `--all` is all that can come out now, unrounded (positions stay open, unlike the teardown's `venue.py withdraw --all`) |
| `ready --need --key [--deposit]` | a duty's setup and funding, a step at a time (`references/duty.md`) |

`open`, `close`, `stops`, `cancel` and `withdraw` change nothing at Aster: each makes every check,
keeps the exact action under its `--key`, and answers `needsApproval`, `card` (run it as it is),
`check` and `confirm`. `confirm` refuses a signature that is not this wallet's over that exact
action, one older than 30 minutes, and a key with nothing waiting.

## The quote, field by field

| Field | Means |
| --- | --- |
| `market`, `side`, `size`, `leverage` | passed to `open` as they are |
| `price` | a market order: the average price the book fills that size at now. A limit order: the limit |
| `worst_price` | a market order: the furthest price a fill may reach; passed to `--worst-price` |
| `limit_price` | a limit order; passed to `--limit` |
| `position_usd`, `margin_usd` | the position in dollars, and the owner's own money behind it |
| `fee_usd` | Aster's fee to open it |
| `funding` | who pays whom now, and `ratePct` of the position each time |
| `available_usd` | what the account can put behind a new position now |
| `max_leverage` | the most Aster allows on this market for a small position |
| `liquidation_price_est`, `move_to_liquidation_pct`, `liquidation_line` | where Aster would liquidate it, and the sentence to say first, word for word |
| `stop_loss`, `loss_at_stop_usd`, `take_profit`, `gain_at_target_usd` | the triggers as Aster will take them, and the result at each, fees counted |
| `tradeable`, `reasons`, `warnings` | whether `open` would be allowed, why not, and what to say either way |

## What it keeps, and where

| File | Holds |
| --- | --- |
| Butler's vault, item `aster.<wallet>` | Butler's trading key for this wallet. Never look for it or print it |
| `~/.aster-dex/markets.json` | Aster's market list, for ten minutes |
| `~/.aster-dex/pending-<key>.json` | an action waiting for its card |
| `~/.aster-dex/orders.json` | which market each key's order is on |
| `~/.aster-dex/ready.json` | a duty's setup steps, per wallet and key |
