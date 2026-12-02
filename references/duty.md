# Running this skill in a duty

A duty trades Aster from its own wallet, with an Aster account of its own, and runs the same helper
commands as a chat. Read this before filing one. One position opened and closed at a target or
stop (opened now or once a price is reached, up to N times, closed by a time too) is the
`aster-trade` template (`SKILL.md`, Duty usage), with no code to write; everything below about the
owner's yes and filing still applies to it. Anything else: write the program the way the
duty-code skill shows.

## Before filing: the owner's yes

A duty has nobody to ask, so everything `SKILL.md` asks for before an open is settled when the
duty is proposed, in the owner's own words: the market, long or short, the dollars of their own
money and the leverage of each open; what opens a position and what closes it (a price, a time, a
stop); the most the duty may hold at once, and the most it is funded with. Butler does not choose
any of these. Then say, before they agree:

- the duty's wallet gets its own Aster account, and Butler a key to trade its futures (no
  withdrawal, no spot), approved by the duty's own wallet;
- the duty signs its own Aster steps from its own wallet, with no card each time;
- leverage in dollars, and that Aster liquidates a position that moves far enough against it
  (isolated: only that position's margin). The duty reports the liquidation price after each fill.

Their yes to the duty, after hearing this, is the say-so for every open it makes inside those
rules.

## Filing it

File the duty with its own new wallet (`"wallet": "new"`), its funding card (`fundUsdc`, the
owner's figure, USDC on Base) and `"autoExecute": true`. That is one owner card. **Always send
`"autoExecute": true` on the create itself**: without it the key's approval and every order wait on
a card, and the key's approval lapses after about 2 minutes.

Size the funding card for the margin of every position the duty may hold at once, plus about 3%
for the move to USDT on BNB Chain and Aster's fees. Tell the owner which card they will see before
it is filed, and that the duty starts the moment they approve it: it approves its key, moves the
money into Aster, and trades once Aster credits it, a few minutes later.

## On the main wallet

A duty filed with no wallet of its own signs as the owner's main wallet, so its Aster account is
**the owner's own**, the one chat trades in. Prefer its own wallet; use the main wallet only when
the owner asks, and say first: it trades next to what they hold there from chat and must close
only what it opened (keep its markets and sizes in `bevo.state`); its deposit is a send from the
main wallet, always a card; deleting the duty closes nothing at Aster. `status` and `ready` answer
`walletScope: "main"` then.

## Calling the helper from a duty

- Every command by its bare name (`python3`, `acp`, `bevo-wallet`). The helper's own path is the
  one exception: write in full the folder `echo "${BEVO_SKILLS_DIR:-$HOME/skills}/aster-dex/scripts"`
  prints in the chat that files it. Never `~` or `$HOME` in the duty.
- Never pass `--owner`: the helper reads the duty's wallet from Butler's server.
- One command at a time.
- It prints one JSON object, which `r = bevo.run([...])` reads: `r.ok` is `True` for every answer,
  whatever `status` says (`ready`'s step, an order's `open`). Only `r.ok is False` is a refusal
  (`r.message`); `r.ok is None` (no answer) is unknown: look an order up by its key before anything
  is sent again.

## What signs by itself

With `"autoExecute": true`: the key's approval (inside `ready`), `open`, `close`, `stops`, `cancel`
and `withdraw` are signed by the duty's wallet and carried out in the one command (`done: true`),
with no `card`, `check` or `confirm` step. An answer with `needsApproval: true` and `filed: true`,
or `ready` answering `setup_card`, means the duty was not filed to sign by itself: report it with
`bevo.fail()` and stop; never run `card`.

## Setting up, before any trading

The program starts the moment the owner approves the funding card. Set up above the trigger loop
as well as in it (an hourly duty's first tick can be an hour away):

```sh
python3 <ASTER_SCRIPTS>/aster.py ready --need <USD> --key <duty>:setup [--deposit <USD>]
```

`<duty>` is the duty's own id, `bevo.SERVICE_ID`: Butler's ledger holds the owner's keys across all
their duties (`ready` adds the wallet to its own keys too). `--need` is what the next open needs
free (its margin plus a little for the fee); `--deposit` what to send in when short (the shortfall
plus 2% if left out). It approves the key, then from the duty's own wallet moves the funding
card's USDC on Base to USDT at the wallet's own address on BNB Chain (`acp trade`), sends that USDT
to Aster's vault (a send from a duty's own wallet runs hands-free), and reads until Aster credits
it. One send per step per `--key`, ever. Never deposit with your own `acp trade --recipient`:
Aster credits whoever sent the USDT. Its `status`:

| `status` | Do |
| --- | --- |
| `ready` | trade |
| `bridging`, `depositing`, `crediting`, `waiting_funds`, `deposit_card` | trade nothing this tick; the next tick carries on |
| `setup_card` | the wallet does not sign by itself: `bevo.fail()` and stop |
| `deposit_failed`, `short` | stop: note `why` and finish |

## Each tick

1. `ready` answered `ready`.
2. The owner's rule decides from this tick's reads: `market --market <M>` (`price`) and
   `position --market <M>` (`held`, `size`, `pnlPctOfMargin`, `movePct`).
3. To open, one command quotes and opens:

   ```sh
   python3 <ASTER_SCRIPTS>/aster.py open --market <M> --side <SIDE> --margin <USD> --leverage <N> \
     [--take-profit-pct <P>] [--stop-loss-pct <P>] [--pct-of <BASIS>] --key <duty>:open:<n>
   ```

   `<BASIS>` is `margin` or `price`. The target and stop are placed **at Aster** with the open, as
   percents from the fill (`--pct-of margin`, the default: on the owner's money, so a 5% target at 2x is a 2.5% move). An
   error ending `Nothing was sent` left the key unused: the same key next tick.
4. To close on the duty's own rule: `close --market <M> --key <duty>:close:<n>`.
5. Note the size, price and `position.liquidationPrice` after an open. Once `held` turns false,
   `position --market <M> --since <unix seconds of the open>` answers `realizedSince`
   (`realizedPnlUsd`, `feesUsd`).

A re-run with the same key answers `replayed: true` and places nothing. After an unclear answer,
`order --key <that key>` before anything else.

## Ending it

When the owner deletes the duty, Butler closes its Aster account out by itself (`scripts/venue.py`:
cancel every order, close every position, withdraw the USDT to the duty's wallet with its two
signatures, signed by the wallet) and brings the wallet's money home. Never run that yourself, and
touch nothing in the account while it closes out.
