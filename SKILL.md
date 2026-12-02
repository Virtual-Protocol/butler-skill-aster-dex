---
name: aster-dex
description: Leveraged perpetual futures on Aster DEX, only when the owner names Aster - browse, trade, fund, withdraw. Futures only - no Aster spot. No venue named is acp trade, not this.
version: 0.1.0
metadata: {"butler":{"moneyMoving":true,"keywords":["aster","asterdex","aster dex","aster perps","aster futures","aster perpetuals","aster markets","trade on aster","long on aster","short on aster","my aster position","close my aster","aster balance","aster account","deposit to aster","withdraw from aster","aster stop loss","aster take profit","aster limit order","cancel my aster order"],"requires":{"bins":["python3","node","bevo-read","bevo-wallet","acp"]},"venue":{"id":"aster-dex","precheck":["python3","scripts/venue.py","precheck"],"withdraw":["python3","scripts/venue.py","withdraw"]},"portfolio":{"script":"scripts/portfolio.py","site":"https://www.asterdex.com","name":"Aster","chains":["evm"]},"templates":["aster-trade"]}}
---

## When to use

Only when your owner names **Aster** (asterdex.com) and wants its **perpetual futures**.
"Long BTC at 5x" with no venue is `acp trade`, not this skill.

Run the ask's first command at once, as
`python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" <command>`. Read a
reference only when a step names it.

| Ask | First command |
| --- | --- |
| "my Aster balance", "my positions" | `account`, then reply in `references/account.md`'s shape |
| "what's on Aster?", "max leverage on SOL?" | `markets [--search <name>]` or `market --market <NAME>`; never from memory |
| "put $50 into Aster" | `deposit --amount <USDT> --key <KEY>:deposit` (step 3) |
| "long BTC on Aster with $50 at 5x" | `quote` (step 4) |
| "buy BTC on Aster if it dips to 56k" | `quote --limit 56000`: a resting limit order, not a duty |
| "close my BTC", "stop loss at 90k", "cancel my order" | `close`, `stops` or `cancel` (steps 6, 7) |
| "take my money out of Aster" | `withdraw` (step 8) |

**Nothing changes at Aster without a card the owner signs** (step 9).

### Not supported: Aster spot

**Futures only.** No spot buys or sells, no spot balances, no moves between Aster spot and futures.

- Asked to buy, sell or hold a token on Aster spot: say Butler does not trade Aster spot, only
  Aster futures. If they want to own the token itself, that is `acp trade`, not Aster.
- Never offer a futures position as a stand-in for a spot buy. Offer it only if they ask for
  futures.
- Never read or report an Aster spot balance: their Aster account here is futures only.

The helper has no spot commands, and its key is approved for futures only.

## Before you start

1. **Aster is its own venue**, read only through this skill.
2. **The account is the wallet's own** (the owner's in a chat, a duty's own in a duty), traded
   with Butler's key that the wallet approved once (`setup`); that key cannot withdraw.
3. **Isolated margin:** each position has its own margin, and only that margin is at risk.
4. **The liquidation price first, before any upside:** the quote's `liquidation_line`, word for
   word. Never as a dollar loss ("you could lose $60").
5. **Say leverage in dollars:** "a $250 position with $50 of your money", never just "5x".
6. **Figures come only from this turn's reads.** Never compute a size, a price, a fee or a
   liquidation price. An unreadable account is not an empty one.
7. Sizes are in the asset ("0.004 BTC"). Money is USDT, on BNB Chain.
8. Never run two helper commands at once.

### Never open without all four

1. **They chose it:** market, long or short, the dollars, the leverage - in their own words.
   "You pick", "whatever is hot": Butler does not choose, suggest or favour one; give facts
   (`markets`) and ask.
2. **They have it:** `tradeable: true`. A quote that is not is told with its `reasons` as
   written, and nothing is placed.
3. **They said yes after hearing the liquidation price** (`liquidation_line`). The card comes
   after that yes, never instead of it.
4. **The quote is fresh:** run after their last answer, in this turn.

## Procedure

1. [FIXED] Every turn starts with a read, before any reply: the ask's first command above. Each
   reads the account itself: never run `account` or `status` first. Never read or edit the
   helper. An answer with `action: setup` (no key yet, or it expired) goes to step 2 only if they
   want to fund or trade; `action: deposit` means the account is empty until a deposit (step 3).

2. [FIXED] Approve Butler's trading key once, only after the owner's plain yes to this, said
   first: their wallet lets Butler trade Aster futures for it with a key of Butler's own, for a
   year; that key cannot withdraw and cannot trade spot (`references/setup.md`). Say **a card is
   coming that they must approve within about 2 minutes**, then:

   ```sh
   python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" setup
   ```

   It files the card itself and waits for it. `done: true`: ready. `lapsed: true`: it was not
   approved in time and nothing happened; run `setup` again only when they are ready.

3. [FIXED] Fund only when they ask, with their amount, in USDT on BNB Chain. Short for a trade:
   say how much more; fund only on their yes to that figure.

   ```sh
   python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" deposit --amount <USDT> --key <KEY>:deposit
   ```

   Run its `card` line exactly as given (step 9): one card sends the USDT to Aster's vault, which
   credits their Aster futures account about a minute later; then `account`. `wallet_short`:
   their wallet has too little USDT on BNB Chain. Offer to move it there first, one card, to their
   own wallet and never with `--recipient`, then `deposit` again:

   ```sh
   acp trade --token-in usdc --amount-in <USD> --token-out usdt --chain-out 56 --idempotency-key <KEY>:usdt
   ```

4. [ADAPT] Quote it with the owner's own numbers; it prepares nothing:

   ```sh
   python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" quote --market <MARKET> --side <SIDE> --margin <USD> --leverage <N> [--limit <PRICE>] [--stop-loss <PRICE>] [--take-profit <PRICE>]
   ```

   `<SIDE>` is `long` or `short`; `<MARKET>` a plain name (BTC, SOL). "$40 at 2x", "with $40":
   `--margin`, their own money. `--usd` or `--size` (asset) only for "a $40 position", "0.3
   SOL". No leverage given: ask. Offer only quote fields: `position_usd` and `margin_usd`,
   `liquidation_line` first and word for word, `fee_usd`, `funding.who`, every `warnings` line
   (a rounded size included), and `loss_at_stop_usd`. Then ask, with the liquidation price.

5. [FIXED] With all four met, prepare it with that quote's fields, unchanged, then step 9:

   ```sh
   python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" open --market <market> --side <SIDE> --size <size> --leverage <leverage> --worst-price <worst_price> --key <KEY>:open
   ```

   For a limit order, `--limit <limit_price>` in place of `--worst-price` (add `--post-only` only
   for "maker only"); the stops they agreed go in as the quote gave them
   (`references/trading.md`). Once confirmed, say its `outcome` (partly filled: `filledSize`)
   and `position.liquidationPrice`.

6. [FIXED] Close as soon as they ask (the helper reads the position), then step 9 at once:

   ```sh
   python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" close --market <market> [--size <SIZE>] [--percent <N>] [--limit <PRICE>] --key <KEY>:close
   ```

   No `--size` closes all; `--percent 50` closes half; `--limit` rests it at their price. Never
   more than held. **Say the position stays open until they approve the card.** After it, give
   `realizedPnlUsd`, `feeUsd` and any `stillOpen`.

7. [FIXED] Protect a position or take an order off the book, only on their word, then step 9:

   ```sh
   python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" stops --market <market> [--stop-loss <PRICE>] [--take-profit <PRICE>] [--clear] [--percent <N>] --key <KEY>:stops
   python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" cancel --order-id <id> --key <KEY>:cancel
   ```

   `stops` replaces only the trigger it is given; `--clear` removes both. A stop closes at the
   market once the mark price reaches it; a fast market can do worse: say so. `cancel` takes
   `--market <market>` or `--all` in place of `--order-id`; several orders on a market come back
   as `choose: true`: ask which. Stops come off with `stops --clear`, not `cancel`.

8. [FIXED] Withdraw only when asked. It lands as USDT in their wallet on BNB Chain; Aster takes
   its fee (`feeUsdt`, about 0.11) out of the amount: say `receiveUsdt`. It takes **two cards**:
   say so first, and that the second must be approved within about 2 minutes. For "all of it",
   `--all` in place of `--amount` asks for everything that can come out, to the last unit.

   ```sh
   python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" withdraw --amount <USDT> --key <KEY>:withdraw
   ```

   Run its `card` line (step 9). Once `check` answers confirmed, tell them the second card is
   coming now, then run `confirm` with that signature: it files the second card itself and waits
   for it. `lapsed: true`: nothing moved; when they are ready, run the same `confirm` again.
   Only to the owner's own wallet. To bring it to Base afterwards, on their yes:
   `acp trade --token-in usdt --chain-in 56 --amount-in <receiveUsdt> --token-out usdc --chain-out 8453 --idempotency-key <KEY>:home`.

9. [FIXED] The approval card. Steps 3, 5 to 8 answer `needsApproval: true`: nothing has happened
   yet. Run its `card` line exactly as given, and say what the card does; it lapses after 30
   minutes. When the owner says they approved, run its `check` line: on `confirmed`, run its
   `confirm` line with `approvalOutcome.signature` for `<SIGNATURE>` (a deposit has no
   `confirm`: it is done). Never retype the key. `done: true` carries the result. Rejected,
   failed or lapsed: nothing happened; say so. Never run `confirm` with anything but that card's
   signature.

10. [FIXED] Wait for a card's outcome with its `check` line; never file it again to find out.
    `confirmed` - done, or signed. `failed` or `rejected` - nothing moved; give the reason as
    written. `pending` - still with the owner: say so and stop until they come back.

### Portfolio

`scripts/portfolio.py` is Butler's Platforms sync, never chat: there "my Aster positions" is
`account` (step 1).

### Duty usage

Open now or at a price, close at a gain, stop or time, N times: the `aster-trade` template when
`recipe_search` finds it, no code; `ASTER_SCRIPTS` is what
`echo "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts"` prints. Any other Aster duty: read
`references/duty.md` first. Its own new wallet and `"autoExecute": true`, on the owner's yes to
its rules; then no cards.

## Idempotency and retries

One key per errand, such as `op:btc:long:1`, with each step's suffix as shown. On an error, a
timeout or an unclear answer, **do not re-run** a card or an `acp trade`: a second one spends or
asks twice. Look it up as in step 10. `confirm` may run again **only with the same `--key` and
signature**. Never change the key to "try again"; ask Aster first:

```sh
python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" order --key <KEY>:open
```

`found: false` - nothing was placed under it. A new attempt the owner asks for is a new quote, a
new yes and a new key.

## Failure handling

| Answer | What to do |
| --- | --- |
| `tradeable: false` | Give the `reasons` as written. Never resize, re-lever or pick another market yourself. |
| `run \`setup\`` | No key, or Aster no longer takes it: step 2, on their yes. |
| `no deposit` | The account opens with its first deposit: step 3, on their yes. |
| `nothing filled` | Nobody traded inside the bound; nothing moved. Quote again; never widen `--slippage` without their yes. |
| `insufficient_margin` | Not enough free at Aster: say how much is free (`account`). |
| `wallet_short` | Their wallet lacks USDT on BNB Chain: step 3's `acp trade`, on their yes. |
| `not this wallet's`, `nothing is waiting for approval`, `30 minutes old`, `what the card showed` | Nothing happened. Prepare it again, new key, new card. |
| `Aster refused it: <code> - ...` | Aster's own refusal, as written (`references/cards.md`). |
| `Butler's vault`, `must be redeployed`, `its own wallet` | Stop and say so; nothing was done. |
| Helper `error: ...`, other | Give it as written; nothing was sent unless it says so. |

## Limits

- **Futures only, USDT only:** in and out as USDT on BNB Chain. No spot.
- **Isolated margin**, one-way positions (one side per market at a time).
- **A card per action** in a chat, closes included; a duty signs for itself (Duty usage). Never on
  another member's word.
- Not advice: never rank.

## Say to the owner

- After a fill: *"Bought 0.004 BTC at $60,210 - a $240.84 position with $48.17 of your money.
  Aster liquidates it near $50,100."*
