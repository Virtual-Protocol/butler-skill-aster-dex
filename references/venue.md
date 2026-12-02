# How Aster futures work

- **Perpetual futures**, settled in USDT: no expiry, the price tracks the coin through funding.
- **Funding** every few hours (`market` gives the rate and the next time): positive, longs pay
  shorts; negative, shorts pay longs. A position held for weeks can pay a noticeable amount.
- **Isolated margin** here: each position has its own margin and is liquidated when its loss
  nears that margin; nothing else in the account is touched. Aster sets the liquidation price;
  the quote's figure is an estimate and `account` has Aster's own.
- **Leverage** is capped per market and per position size (`max_leverage` in the quote is the cap
  for small positions; a bigger one may get less).
- **Mark price** drives liquidations and stops; it can differ from the last trade.
- **Smallest order** about $5 of position on most markets, in steps of each market's size step.
- **Money** in and out as USDT on BNB Chain only. A deposit is credited about a minute after the
  send; a withdrawal reaches the wallet within a minute or two.
- **Futures only** in this skill: Aster's spot market is not used.
