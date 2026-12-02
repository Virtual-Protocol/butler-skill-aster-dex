# Reading the Aster account

`python3 "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts/aster.py" account` is the one read for
balance, positions, open orders and stops. Relay its figures; never work one out.

## Fields

| Field | Means |
| --- | --- |
| `exists` | `true` once Aster has the account. `false` (`action: deposit`): no deposit yet, and the account opens with the first one. `null` (`action: setup`): Butler has no key for it yet |
| `equityUsd` | what the account is worth now: cash plus or minus every open position's result |
| `walletUsd` | USDT in the account, before open positions' results |
| `availableUsd` | what can go behind a **new** position now |
| `withdrawableUsd` | the most a withdrawal can ask for now |
| `unrealizedPnlUsd` | all open positions together, at the mark price |
| `positions[]`, `orders[]`, `stops[]` | below |
| `agentExpiresInDays` | days left on Butler's key; under 14, offer `setup --renew` |

### A position

| Field | Means |
| --- | --- |
| `market`, `side` | `BTCUSDT`, `long` or `short` |
| `size` | units of the asset; what `close --size` is checked against |
| `valueUsd`, `marginUsd`, `leverage` | say the dollar size and the owner's money in it, not just the multiple |
| `marginMode` | `isolated` (the default here: only `marginUsd` is at risk) or `cross` |
| `entryPrice`, `markPrice` | the average entry, and Aster's mark price now |
| `pnlUsd` | the result if it closed at the mark, before the closing fee; say "about" |
| `liquidationPrice` | Aster's own figure for where it is liquidated |
| `stopLoss`, `takeProfit` | the trigger prices waiting on it, if any |

### An order or stop

`orderId` (what `cancel` takes), `clientOrderId` (the key it was placed with), `market`, `side`,
`type`, `price` or `trigger`, `size` (`whole position` for a stop that closes all of it),
`filled`, `what` (one line to say).

## How to reply

Lead with `equityUsd` and `availableUsd`, then each position in one line: side, size, market,
dollar value and the owner's money in it, the result, the liquidation price, and the stops.
