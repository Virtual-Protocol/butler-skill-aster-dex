# Butler's Aster trading key (`setup`)

Aster lets a wallet approve another key, an "agent", to trade its futures account. Butler makes
one such key per wallet, keeps it in Butler's vault (the venue credential `aster.<wallet>`, never
on disk, never printed) and trades with it. The wallet itself signs only three things: this
approval, and the two signatures of a withdrawal.

## What the owner approves

One card, from their wallet, signing Aster's own registration message (`AsterSignTransaction`,
BNB Chain). It says, in Aster's words:

| Field in the message | Means |
| --- | --- |
| `agentName` | `Butler-<8 hex>`, one name per key |
| `agentAddress` | the key Butler trades with |
| `expired` | a year from now; `setup --renew` replaces it before then |
| `canPerpTrade=true` | it may trade futures |
| `canSpotTrade=false` | it may not trade spot |
| `canWithdraw=false` | it may not withdraw: only the wallet can |

Before filing it, say in one message: Butler gets its own key to trade Aster futures for this
wallet, for a year; it cannot withdraw and cannot trade spot; and **the card must be approved
within about 2 minutes**, because Aster accepts the approval only while it is fresh. Their yes to
that is the say-so.

## How it runs

`setup` files the card itself and waits up to about 100 seconds for the approval, then sends it to
Aster at once:

- `done: true` - the key is approved. Nothing is in the account until a deposit.
- `alreadySetUp: true` - a key is already approved and Aster lists it; nothing was filed.
- `lapsed: true` - not approved in time. Nothing happened at Aster; the card is void. Run
  `setup` again only when the owner is ready to approve at once.

A new key replaces Butler's old one by a new name; an expired key needs no clean-up. Aster's
own app shows these keys under the wallet's API management.

In a duty filed with `"autoExecute": true`, the duty's wallet signs the approval at once, with no
card (`ready` does it).
