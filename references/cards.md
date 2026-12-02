# Cards, records, fees and error codes

## Approval Card Display

Every card is signed by the wallet the Aster account belongs to, and the helper writes it from
the action itself, never from the chat. Three kinds:

- **The approval of one action** (`open`, `close`, `stops`, `cancel`): a `VenueAction` for
  `asterdex.com` whose signed `summary` titles the card: *asterdex.com asks: {summary}*, in the
  owner's app language (English, Korean or Chinese). Butler's trading key then sends the order.

  | Action | Summary (English) | Signed rows |
  | --- | --- | --- |
  | Open | *Open long 0.004 BTC @ 5x · SL 58000 · TP 66000* | market, side, size, leverage, price, stopLoss, takeProfit |
  | Close | *Close 0.004 BTC* (`· limit P` at a price) | market, size, price |
  | Stops | *Set SL 58000 on BTC long*, *Remove SL and TP on BTC long* | market, side, size, stopLoss, takeProfit |
  | Cancel | *Cancel one BTC order*, *Cancel 3 BTC orders*, *Cancel all 5 orders* | market, orderId or count |

  Each also signs a key, a hash of the exact action and a deadline (30 minutes). `confirm`
  rebuilds every row from the hashed action and does nothing if one differs.
- **Aster's own messages**, shown as Aster wrote them: the key approval (`setup`, one
  `AsterSignTransaction` message) and a withdrawal's two signatures: an `Action` from `Aster`
  (type Withdraw, destination, amount, fee) and then the request itself, an
  `AsterSignTransaction` message on chain 1666. The second is filed by `confirm` and must be
  approved within about 2 minutes.
- **A deposit**: one send of USDT on BNB Chain to Aster's vault (the address `deposit` answers as
  `to`), which credits the sender's futures account.

`reading` adds what the signed rows do not say (the position in dollars, the liquidation price,
Aster's fee). In a duty whose wallet signs by itself, the same signatures are made with no card.

## Fees

Aster's taker fee on an order that fills at once, a lower maker fee on a resting limit order that
someone else fills (`fee_usd` in the quote, `feeUsd` on the fill). A withdrawal pays Aster's fee,
about 0.11 USDT, out of the amount.

## Error Codes

The helper exits `1` with one line, `error: ...`, written to be said as it is.

| The line says | Means | Do |
| --- | --- | --- |
| `run \`setup\`` | no key for this wallet, or Aster no longer takes it | `setup`, on their yes |
| `no deposit` | Aster opens the account with its first deposit | `deposit`, on their yes |
| `the owner's card was rejected` / `expired` / `failed` | nothing was signed | say so |
| `Butler's vault could not be used` / `did not answer` | the vault would not answer | stop and say so |
| `Aster refused it: -2019 ...` | not enough margin | `account`, say what is free |
| `Aster refused it: -4164 ...` / `-1111 ...` | below Aster's smallest order, or a size or price off its step | quote again |
| `Aster refused it: -2021 ...` | a stop that would trigger at once | a trigger on the other side of the mark |
| `Aster refused it: -4131 ...` | a price outside Aster's band around the mark | quote again |
| `cannot reach Aster` | no answer | nothing is known; read again later |
