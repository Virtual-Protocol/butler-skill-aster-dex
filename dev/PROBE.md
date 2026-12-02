# Aster V3 probe: what was run and what it showed

A probe script run against Aster's live APIs in December 2026: on testnet with throwaway keys, and on
mainnet with a Butler test account whose main wallet signed through Butler's server. The script, its
raw requests and its keys stay with the maintainer and are not in this repository.

## Signing and agents

| # | Question | Answer | Where |
|---|---|---|---|
| Q1 | Domain `chainId` for `registerAndApproveAgent`'s `Message{msg}` | **56.** 1666 fails `-1000 Signature check failed`. Testnet also takes 714. | testnet; mainnet |
| Q2 | Is an empty `ipWhitelist` part of the signed message? | Either way works: `&ipWhitelist=` signed and sent, or left out of both | testnet |
| Q3 | Domain `chainId` for agent-signed requests | **1666 on mainnet, 714 on testnet** | both |
| Q4 | Signed calls before any deposit | `400 -5050 "This function can only be used after deposit"`, checked **before** the signature (a wrong key also gets -5050). `GET /fapi/v3/agent` is exempt. | both |
| Q5 | Parameter order in the signed string | **Any order, as long as the string signed is the string sent.** Insertion order and sorted both pass. `user` must be in the signed string (left out: `-1000`). Signing a sorted string but sending it unsorted fails. | mainnet |
| Q6 | Nonce | **Microseconds.** Nanoseconds and milliseconds fail as `-1000 Signature check failed`. Accepted from about −58 s to +58 s of now. A nonce already used fails with the misleading `"The request has timed out."`. Nonces must be unique, not increasing. | testnet |
| — | A freshly approved agent | Can fail `-1000` for a few seconds after approval: retry before calling it broken | testnet |
| Q7 | `approveAgent` (builder flow, typed `ApproveAgent`) without registering | Works (`200`) | testnet |
| Q8 | Agent expiry and count | **More than 24 h, at most 366 days.** 24 h gets `Agent expired time too short`, 25 h passes; 367 days gets `{"error":"30000159"}`. At least 11 agents under different names. | testnet |
| Q15 | Who may sign `GET /fapi/v3/agent` | An agent of that wallet. A stranger key gets `400`. | testnet |
| Q18 | Approving again under the **same name** | The new agent replaces the old **in the list only.** The old key is still accepted on `GET openOrders`, `GET agent` and `POST order` (which answered `-2015` permissions, not "No agent found"), but refused on `balance` and `positionRisk`. `DELETE agent` on it answers `No agent found`, so it cannot be revoked until it expires. A deleted agent that was listed gets `-1000 No agent found` everywhere. | testnet; mainnet |
| — | Agent permission flags | Enforced: an agent registered with `canPerpTrade=false` gets `401 -2015 "Invalid API-key, IP, or permissions for action"` on `POST order` | mainnet |
| — | Futures-only agent (`canSpotTrade=false`, `canPerpTrade=true`) | Reads the futures balance, places and cancels a futures order. It can still read the spot account (reads are not gated). | mainnet |
| — | Privy signing for a Butler wallet | `eth_signTypedData_v4` under `eip155:56` is accepted for domains 56 and 1666 | mainnet |
| — | Signing code | `scripts/aster_sign.py` matches viem byte for byte (`tests/test_sign.py`) | local |

## Deposit and withdrawal

| # | Question | Answer | Where |
|---|---|---|---|
| Q9 | Where a plain `USDT.transfer(BSC vault)` lands | **Futures**, credited to the sender, after **64 s**. It clears `-5050` on futures and spot. Spot stays empty. | mainnet |
| Q10 | Agent spot→futures transfer | Not run: out of scope (futures only), and the deposit lands in futures anyway | — |
| Q19 | Are the wallet's own signatures time-bound? | **Registration: yes.** `registerAndApproveAgent` takes a nonce from about 60 s before to 60 s after now (`-1000 "Your device time must match the actual time"` outside it), so its card must be approved and sent within about 2 minutes. **Withdrawal `Action`: no.** Its `nonce` signed 10 minutes earlier was accepted (1 USDT withdrawn). The withdrawal request `Message` carries the request nonce, so it is time-bound like any request. | testnet (registration); mainnet (Action) |
| Q17 | Withdrawal | **The main wallet signs twice:** the `Action` (domain `Aster`, chainId 56) and the request itself as `Message{msg}` (domain `AsterSignTransaction`, chainId 1666, `user` = `signer` = the main wallet), posted to `chainapi /aster-chain/v3/perp/user-withdraw` with `signatureType=EOA`. The agent-signed request fails `-1000 "Ip not in whitelist"` on both fapi and chainapi: an agent withdraws only with an IP whitelist, which Butler's auto-scaling NAT IPs cannot hold. The fee (0.11 USDT on BSC, from `estimateFee`) comes out of the amount: 5 withdrawn, 4.89 arrived within about 30 s. | mainnet |

## Trading

| # | Question | Answer | Where |
|---|---|---|---|
| Q11 | `leverageBrackets` | Answers after a deposit. ASTERUSDT: 200x up to 400 notional, 100x to 600, 75x to 20k, 50x to 200k, 25x to 1M, … | mainnet |
| Q12 | Margin mode | A new account starts **one-way** (`dualSidePosition=false`) and in **multi-asset mode** (`multiAssetsMargin=true`). Under multi-asset, `marginType ISOLATED` fails `-4168 "Unable to adjust to isolated-margin mode under the Multi-Assets mode."`. Turning multi-asset off (`POST multiAssetsMargin false`) and then setting ISOLATED works. Turning multi-asset back on with an isolated symbol fails `-4167`. Switching margin type with an open order fails `-4047 "Margin type cannot be changed if there exists open orders."`. Setting the mode it already has fails `-4046 "No need to change margin type."` (treat as success). | mainnet |
| Q13 | `newClientOrderId` | Reusing the id of a **live** order fails `-4015 "Client order id is not valid."`. Once cancelled, the id can be **reused**. A cancelled order is still found by `origClientOrderId` (status `CANCELED`). An id never placed gets `-2013 "Order does not exist."`. | mainnet |
| Q14 | `countdownCancelAll` | Works (`countdownTime=0` turns it off) | mainnet |
| Q16 | Rate-limit headers | `x-mbx-used-weight-1m` on every call, plus `x-mbx-order-count-10s` and `-1m` on orders. One run of the trading probe (about 15 calls, including two `exchangeInfo`) used about 260 weight of the 2400 per IP. | mainnet |
| — | Hosts | `fapi.asterdex.com` and `chainapi.asterdex.com` answer; `fapi3.asterdex.com` is 403 from here | mainnet |

## What this means for the skill

- **Scope: futures only.** No spot trading, no spot balances in the portfolio, no spot↔futures transfers.
- **Agent:** one name per key (for example `Butler-<yyyymmdd>`), expiry between 25 hours and 366 days, `canPerpTrade=true`, `canSpotTrade=false`, `canWithdraw=false`, no IP whitelist. To rotate: delete the old agent first, then approve the new one under a new name. Never approve again under the same name: the old key keeps working and can no longer be revoked.
- **Requests:** nonces in microseconds, unique per agent, sent within a minute. Sign the exact string sent, `user` and `signer` included.
- **Deposit:** one card, a plain `USDT.transfer` to the BSC vault from the Butler wallet. It lands in futures in about a minute. Until then every signed call answers `-5050`, which the skill should read as "deposit not seen yet".
- **Isolated default:** on first use, turn multi-asset mode off, then set `marginType ISOLATED` per symbol before the first order (`-4046` means it is already set). Change margin type only with no open orders on the symbol.
- **Withdrawal:** two main-wallet signatures, both with a zero `verifyingContract`: the `Action` (chainId 56) and the request `Message` (chainId 1666). The agent cannot withdraw. This adds a second shape to the bevo-server change, and the card has to cover both signatures.
- **Client order ids:** safe to use as idempotency keys while the order is live. After a cancel, the same id can be placed again, so the skill should not rely on a cancelled id staying blocked.
- **Rate limits:** cache `exchangeInfo`; it is the heaviest call.
