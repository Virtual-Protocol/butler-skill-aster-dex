Trades one Aster market from the duty's own wallet: opens now or once the price reaches the
owner's level, lets Aster close it at their target or stop (or closes it after a set time), and
repeats up to `MAX_TRADES` times. It needs the `aster-dex` skill installed: it runs that skill's
helper from `ASTER_SCRIPTS`.

```text
ready (approve the trading key → deposit once if short → credit) → wait for ENTRY → open with Aster's target and stop → watch → closed → again, up to MAX_TRADES
```

It checks once a minute. Setup starts when the program does, the moment the owner approves the
funding card, not on the first tick.

- **Ready.** The helper's `ready` has the duty wallet approve Butler's Aster trading key (futures
  only, no withdrawal; no card in a duty filed with `"autoExecute": true`), and when the account
  cannot cover a trade moves `DEPOSIT_USD` in, with no card: the duty wallet swaps its funding-card
  USDC on Base to USDT at its own address on BNB Chain, then sends that USDT to Aster's deposit
  vault, which credits the sender's futures account (a send from a duty's own wallet runs
  hands-free; a trade naming another address would ask). Then it waits for Aster's credit, about a
  minute. A step the wallet cannot cover yet is tried again later. It never
  deposits a second time.
- **Entry.** `ENTRY: now` opens at once. `below` waits until Aster's price is at or under
  `ENTRY_PRICE` (buy the dip), `above` until it is at or over it (a breakout).
- **Open.** One `open --margin` with `MARKET`, `SIDE`, `MARGIN_USD` and `LEVERAGE`, at the market
  inside a 0.5% bound, with `TAKE_PROFIT_PCT` and `STOP_LOSS_PCT` placed **at Aster**, so they
  close it even while the duty is paused. The fill's note gives the size, price, position, margin
  and Aster's liquidation price.
- **Close.** Aster closes it at the target or stop. `CLOSE_AFTER_HOURS` closes a trade still open
  after that long, at the market. Each close's result (after fees) is noted.
- **Repeat.** With `MAX_TRADES` above 1 it waits for `ENTRY` again after each close. It finishes
  after the last one with the total.

| Setting | Meaning |
| --- | --- |
| `ASTER_SCRIPTS` | full path of the skill's `scripts` folder, as `echo` prints it in the chat; never `~` |
| `MARKET` | Aster market, e.g. `BTC` (USDT-margined) |
| `SIDE` | `long` or `short` |
| `MARGIN_USD` | the owner's own dollars in each trade |
| `LEVERAGE` | whole number; the position is `MARGIN_USD` × this |
| `ENTRY` | `now` (default), `below` or `above` |
| `ENTRY_PRICE` | with `below` / `above`: the price to wait for |
| `TAKE_PROFIT_PCT` | optional, e.g. `5` for "+5%" |
| `STOP_LOSS_PCT` | optional, e.g. `3` closes at −3% |
| `PCT_OF` | `margin` (default): the result on their own money, so at 2x a 5% target is a 2.5% price move. `price`: the price move itself. The same at 1x |
| `CLOSE_AFTER_HOURS` | optional: close a trade still open after this many hours |
| `MAX_TRADES` | how many trades in all, one at a time; 1 by default |
| `DEPOSIT_USD` | optional; what to send into Aster once when short; the shortfall plus 2% by default |

At least one way out is required: `TAKE_PROFIT_PCT`, `STOP_LOSS_PCT` or `CLOSE_AFTER_HOURS`. The
funding card (`fundUsdc`) is at least `DEPOSIT_USD`, or `MARGIN_USD` × 1.03 when it is left out.

## What it will not do

- **Open twice.** Every open and close has its own key; an unclear answer is looked up at Aster by
  that key before anything is sent again. After five opens Aster placed nothing for, it finishes.
- **Add to a position it did not open**, on the owner's main wallet; there it closes only what it
  opened and the cash stays in their Aster account.
- **Withdraw or deposit again.** Deleting the duty closes its Aster account out and brings the
  money home. One deposit, ever; a trade it cannot cover finishes the duty.
- **Resize, re-lever or switch market**, or **sign without auto-execute** (it ends with a note).
