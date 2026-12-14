# Changelog

## 0.1.1

- A link install now gets every file. `SKILL.md` names `references/helper.md` and
  `references/venue.md` as plain paths, and `helper.md` names the three scripts the helper
  needs (`aster.py`, `aster_sign.py`, `vault.mjs`). Before this, an install from the GitHub link
  left those five files out. The agent then fetched the scripts itself, and since they had no
  recorded hash, the Platforms sync and a duty's close-out treated the skill as edited.
- `tests/test_bundle.py` follows the link-install path rules and fails if any shipped reference
  or script can't be reached from `SKILL.md`.
- Platforms: an open position is now worth its margin plus unrealised PnL, never below zero, so
  the row's Cash and positions add up to the account total. Before this, a position showed its
  full size: a $6.50 position on $1.33 of margin read $6.50 under a $1.66 account. The size stays
  as a "Size (USD)" detail. The teardown report (`venue.py`) values a position the same way; it
  used to count margin only, without PnL.

## 0.1.0

- The Platforms row shows Aster's logo: `assets/icon.png`, Aster's roundel from its media kit
  (docs.asterdex.com/resources/media-kit), unaltered, declared as the portfolio's `icon`. The
  Butler never installs it; the app loads it from this public repo.
First version. Aster DEX perpetual futures, futures only (no spot):

- `withdraw` takes exactly one of `--amount <USDT>` and `--all`, as outcome-xyz's `withdraw.mjs`
  does. `--all` asks for Aster's own `maxWithdrawAmount` exactly, and Aster takes its fee out of
  that. The teardown (`venue.py withdraw`) and its precheck no longer round that figure down to
  the cent, so a deleted duty leaves no sub-cent dust at Aster.
- `setup`: the wallet approves Butler's own trading key for its Aster account (futures only, no
  withdrawal, a year), one card that must be approved within about 2 minutes, because Aster accepts
  the approval only while its nonce is fresh. The key is kept in Butler's vault (`aster.<wallet>`).
- Reads: `markets`, `market`, `status`, `account`, `position`, `order`, `fills`.
- `quote`, then `open` / `close` / `stops` / `cancel` on the owner's `VenueAction` card
  (`asterdex.com asks: …`), carried out by `confirm` with that signature. Isolated margin by
  default (multi-asset mode is turned off first, as Aster requires).
- `deposit`: one card sending USDT on BNB Chain to Aster's vault, which credits the sender's
  futures account in about a minute.
- `withdraw`: two cards, Aster's withdrawal `Action` and then the request itself, which must be
  approved within about 2 minutes; the USDT lands in the wallet on BNB Chain, less Aster's fee.
- Duties: `ready` (key approval, Base USDC to the wallet's own BNB Chain USDT, the send to Aster,
  the credit), `open --margin` with percent stops, `position --since`, and the `aster-trade`
  template. `scripts/venue.py` closes a duty wallet's account out on delete; `scripts/portfolio.py`
  is the Platforms row.
- Needs bevo-server to accept a skill's typed data with a zero `verifyingContract` and string
  fields up to 1024 characters (Aster signs its whole request as one `msg`).
