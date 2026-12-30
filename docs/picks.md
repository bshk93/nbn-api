# Draft picks: corrections and protections

Correcting a pick's structure, and trading a protection away or lowering it. How to read a pick is in nbn-today's CLAUDE.md § Draft pick. Moved out of CLAUDE.md on 2026-11-16, word for word; CLAUDE.md keeps a one-line pointer per section.

## Correcting a pick's structure (`routers/picks_structure.py`)

A pick's bands and swaps live in `draft-conveyance-registry.json`, which
overrides the flat `draft-picks.csv` for any structured pick. Trades add to it
(`picks_conveyance.from_trade`); corrections go through one checked path,
`picks_conveyance/restructure.py`, used by both the rosters committee
(`POST /api/picks/structure/preview` / `apply`, `rosters` role, the "Set bands"
editor on `/committees/rosters` → Draft Picks) and the CLI
(`restructure_picks.py pick_rulings/<file>.json [--apply]`). Never hand-edit
the registry, and don't reach for `PUT /api/picks` for this: it writes only
the flat CSV.

Apply refuses a slot no band covers, a draft order that leaves a team without
a pick, a worked example that doesn't hold, a new parity finding, or a
registry that changed since the preview. Each applied change goes to
`edits.jsonl` and, with its reason and spec, to `pick-rulings.jsonl`.

A swap whose worse pick is protected (the 2029 MIA/MIN 1sts) is a swap group
whose priority slot is a `protected` node on `"__slot1__"`; since 2026-10-29
the validator accepts it and the owner field lists the slot's teams.

The registry was seeded once from `curated.py` on 2026-07-19, from the sheet.
Two of its entries were wrong (2027 LAC 2nd, 2029 DET 1st): the seed predated
or misread a trade the flat CSV had right. A band no trade ever gives a team
is the sign of that; the Picks tab's per-pick history shows it.

## What a trade can put on a pick

`_pick_protection_problems` and `_pick_term_problems` (`routers/txn/picks.py`) refuse
terms the conveyance tree can't hold, before the trade is applied:

- A new protection must fall inside the pick's round (1-29, or 31-59 for a 2nd), on a
  pick with no swap or other terms. A swap outranks a protection laid over it, so the
  buyer would get nothing.
- `swap_with` and ladder terms need a pick the sender holds outright. The partner must
  have exactly one free pick that round; every fallback must be the sender's own.
- Every pick in a swap group lists the same claims, so two of them can be one claim.
  One claim can't go to two teams.
- A ladder ties up its picks only until an earlier step conveys (`_ladder_finished`).

A failed registry write is an error, not a log line, and after `save_picks` the rebuilt
tree has to show each pick where the trade sent it (`_unrecorded_pick_problems`).
Until 2026-12-24 all of these passed and the buyer silently got nothing. Tests:
`tests/test_trade_terms_and_rollback.py`.

## Trading a protection away, or lowering it

A protected pick is bands, one per team. Removing the protection by trade is
the protecting team sending its band (a pick asset with that `leaf_id`) to the
team holding the rest; lowering it is the same with a smaller `protection`,
which splits the band (`registry.subdivide_protected_band`). After either,
`registry.normalize_protected` merges a team's neighbouring bands and drops the
entry once one team holds them all, so the pick is plainly owned again rather
than two claims the next trade would refuse as ambiguous; the flat `PROTECTED`
is cleared with it. `_pick_protection_problems` refuses a threshold outside the
sender's band. `TradeAsset.claim` ("protection removed") is server-set by
`_describe_pick_claims` and read by every display. `GET /api/picks/{team}?claims=all`
lists picks where a team holds any band; the plain call doesn't, because `owner`
names only the unprotected recipient. Tests: `tests/test_pick_protection_trades.py`.

A **ladder** protection (keeper `from` keeps the pick if top N, else it goes to
`to`; if protected, `to` gets the fallback picks) isn't bands and isn't a leaf,
so the keeper names it with a plain pick asset sent to the ladder's `to`
(`_ladder_keeper`). Removing deletes the ladder, fallback included; lowering
is `registry.lower_ladder`. A re-trade of a ladder pick moves whichever side
sends it: until 2026-11-13 only `from` moved, which left `sas_tor` owed to TOR
after TOR traded the pick to NOP in Trade 44.

## Pick history before structured trades (`routers/pick_history.py`)

Trades before 2026-02-06 name their picks only in `description`. `pick-history.json`
holds those moves, one per pick per trade, keyed by ledger `trade_id`, so a pick's
provenance can be followed back to founding. `GET /api/pick-history?year=&round=&orig=`
returns the whole chain: these moves plus the ledger's structured ones, in date order.

- It never rewrites a ledger entry, and it never feeds the conveyance registry: the
  registry stays what decides who owns a pick. This file only explains how it got there.
- A move with `trade_id: null` is a pick held from founding (the league started in
  2020-11 with the real NBA's pick ownership, protections and swaps) or a move no trade
  records, inferred from the draft or the 2026-06-20 snapshot. `confidence` and `note`
  say which.
- `PUT` replaces the whole file (admin). It is regenerated from the backfill work, not
  edited a move at a time.

## Trade trees (`routers/trade_tree.py`)

`GET /api/trade-tree/{txn_id}?team=DAL` follows everything DAL received in that trade:
a player to his next move away from DAL (traded → what DAL got back, recursively;
released, renounced, claimed or signed elsewhere → the end), a pick to its next move out
of DAL or, if DAL drafted with it, the player. Picks come from the ledger and
`pick-history.json` (including its `drafts` list, the only record of who was drafted with
each pick before 2026), with the backfill's `confidence`. One side per tree; capped at
depth 8 and 250 trades, and a trade already drawn is marked `repeat`.
