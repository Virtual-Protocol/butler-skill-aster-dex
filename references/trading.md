# Opening, closing and protecting a position

`SKILL.md` has the steps. This is what to ask, what to say, and what each order does.

## First time on Aster

Before the first open, get a plain yes to each, in the same message as that first quote's offer
so one yes covers them and the trade:

1. *"This is leverage: a $250 position with $50 of your money moves five times as fast as the
   coin, both ways. Clear?"*
2. *"Each position has its own margin; if it moves far enough against you, Aster liquidates it
   and that margin is gone. Clear?"*
3. *"You pay or receive a small funding payment every few hours while it is open. Clear?"*

## What they must choose

| | Ask when missing | Never |
| --- | --- | --- |
| Market | "Which one?" - offer `markets --search` hits | pick the "closest" one |
| Long or short | "Up or down?" | assume long |
| Money | "How much of your own money?" (`--margin`) or "how big a position?" (`--usd`) | size it to the balance |
| Leverage | "At what leverage? It goes up to `max_leverage` here." | default to the maximum, or any number |

## A market order (the default)

Once its card is approved, the helper sends an order that fills **now, at `worst_price` or
better, or not at all** (a limit order that is cancelled if it cannot fill at once). It is never
left on the book. `worst_price` is 0.5% past the best price; Aster also bounds every price to a
few percent of its mark price, which the quote warns about.

- `filled` - say the size, the average price, then `position.liquidationPrice`.
- `partly filled` - say what filled. The rest is a new quote and a new yes.
- `nothing filled` - the price moved away. Nothing happened. Quote again.

## A limit order ("buy SOL at 70")

Quote with `--limit <PRICE>`, then `open` with `--limit` in place of `--worst-price`. It rests
until it fills or they cancel it. Say: it may never fill; its margin is held while it waits; it
can fill while they are away. `--post-only` only for "maker only".

## Stops

A stop loss or take profit waits at Aster on the **mark price** and closes the whole position at
the market when reached (`stops --percent` or `--quantity` covers part of it). A fast market can
fill worse than the trigger: say so. Set with the open (`--stop-loss`, `--take-profit` from the
quote), or later with `stops`. They stay at Aster while Butler is away, and Aster removes them
when the position closes.

## Closing

`close` sends a reduce-only order: at the market within 0.5% of the price when it is confirmed,
or resting at `--limit`. It can never open the other way. After a full close, stops left on the
market are cancelled.
