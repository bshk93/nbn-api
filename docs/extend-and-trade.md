# Extend-and-trades (§ 6.2)

A trade that only happens if a player in it first agrees to an extension.
Code: `routers/extend_and_trade.py`. Tests: `tests/test_extend_and_trade.py`.

It ties together two records that already have their own pipelines: a PO-EXT
proposal of kind `extend_and_trade` (`routers/poext.py`) and a TRC request
(`routers/trade_requests.py`).

## The steps

| # | Who | What | Proposal | Request |
|---|---|---|---|---|
| 1 | The team that has the player | Drafts the extension, then `POST /api/trade-requests` with `extension_proposal_id` | `draft` | `awaiting_consent` |
| 2 | Every team | Consents to the trade, extension included | `draft` | `awaiting_extension` |
| 3 | The team that has the player | Submits the extension. PO-EXT votes | `submitted` | `awaiting_extension` |
| 4 | PO-EXT head | Finalizes as agreed. **Nothing is written** | `agreed`, with `awaiting_trade` | `balloting` |
| 5 | TRC head | Finalizes. Both are written together | `agreed`, `txn_id` set | `finalized` |

The extension can't be submitted before step 2 is done, so the player never
votes on a move a team hasn't agreed to. The news of the extension goes out at
step 5, not step 4.

## If one half dies

| What happened | The other half |
|---|---|
| The player says no, or the proposal is voided | Request `withdrawn`, with `withdrawn.cause: "extension"` |
| That vote is reopened, or the void is undone | Request goes back to `awaiting_extension` |
| An agreed vote is reopened before the trade is done | Request goes back to `awaiting_extension`; TRC ballots are cleared and kept in its history |
| Trade withdrawn or rejected, extension still a draft | The draft comes loose and can be tied to another trade |
| ...extension submitted | Proposal `voided` |
| ...extension agreed | Proposal `lapsed`. Nothing was written. It can't be reopened |

## Rules worth knowing

- **The NBA's limits apply** (`_extend_and_trade_limits`): 4 seasons from the one
  it is signed in, Year 1 up to 120% of prior salary or EAPS, 5% raises. They
  also cover a veteran extension within six months of the team trading for the
  player, or trading first and extending the next day would get around them.
- **New terms need consent again.** A change to `contract` or `promises` clears
  every consent and the agreement date. A new pitch doesn't. An edit to a
  proposal the committee returned counts when it's resubmitted.
- **Cap position is the acquiring team's.** `_extension_payer` works out the
  first extended season for the team he goes to, after the trade's other
  players move. The validator and the fact sheet both use it.
- **The trade is checked before the extension is on the ledger.** The new
  extension would otherwise trip its own § 4.5 six-month freeze. The freeze
  applies to him from then on.
- **Neither half can be forced past a failed extension check.** A TRC head can
  force the trade's own checks; a failed extension comes back with
  `can_force: false`.
- **One write, all or nothing.** `apply_trade(..., extension=)` writes both
  under one lock. If either fails, every file goes back, `player-bios.json`
  included. The trade's ledger entry carries `extension_txn_id`.
- **Lock order:** `poext._poext_lock`, `trade_requests._trc_lock`, `_txn_lock`.
- Transactions entered directly at `/transactions` don't use any of this.

## Fields

- Proposal: `trade_request_id`; `awaiting_trade: {request_id, link}` between
  steps 4 and 5 (also on the vote's `final`). Listed proposals carry
  `trade: {request_id, status, parties, to_team, link}`.
- Request: `extension`, the terms its teams consented to, or null;
  `validation.extension: {status, legal, checks, fact_sheet}`;
  `finalized.extension_txn_id`.
