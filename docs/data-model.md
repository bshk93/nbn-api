# Data Model

All files live in `/var/lib/nothing-but-stats/`.

---

## player-bios.json

The source of truth for all player identity and contract data. Keyed by slug (`"last-first"` lowercase, hyphenated).

```json
{
  "achiuwa-precious": {
    "name": "ACHIUWA, PRECIOUS",
    "pos": ["PF", "C"],
    "dob": "1999-09-19",
    "college": "Memphis",
    "country": "Nigeria",
    "draft_year": 2020,
    "draft_round": 1,
    "draft_pick": 17,
    "photo_url": "https://...",
    "height": "6'8\"",
    "weight": 225,
    "wingspan": "7'1\"",
    "type": "player",
    "cap_holds": "27-28:PLAYER_OPT,28-29:UFA",
    "salaries": {
      "25-26": "$6,312,716",
      "26-27": "$6,628,352"
    },
    "guaranteed": {},
    "guarantee_dates": {}
  }
}
```

### Field reference

| Field | Type | Description |
|---|---|---|
| `name` | string | `"LAST, FIRST"` uppercase |
| `pos` | string[] | Subset of `["PG","SG","SF","PF","C"]` |
| `dob` | string | ISO date `"YYYY-MM-DD"` or `""` |
| `college`, `country` | string | |
| `draft_year`, `draft_round`, `draft_pick` | int\|null | |
| `photo_url`, `height`, `wingspan` | string | |
| `weight` | int\|null | Pounds |
| `type` | string | `"player"`, `"two-way"`, `"dead"`, or `""` |
| `cap_holds` | string | Comma-separated `YEAR:TYPE` pairs — see below |
| `salaries` | object | `{"YY-YY": "$N"}` — current contract years only |
| `guaranteed` | object | `{"YY-YY": "$N"}` — guaranteed portion for NON_GTD years |
| `guarantee_dates` | object | `{"YY-YY": "YYYY-MM-DD"}` — date salary becomes fully guaranteed |

### cap_holds format

Comma-separated `YEAR:TYPE` pairs, e.g. `"26-27:PLAYER_OPT,27-28:UFA"`.

Valid types: `UFA`, `RFA`, `PLAYER_OPT`, `TEAM_OPT`, `NON_GTD`

- `PLAYER_OPT` / `TEAM_OPT` — option years (salary entry exists in `salaries`)
- `UFA` / `RFA` — cap hold after contract ends (salary entry = hold amount)
- `NON_GTD` — non-guaranteed year; `guaranteed` and/or `guarantee_dates` may have additional data

### type field

- `"player"` — standard contract, on a roster
- `"two-way"` — two-way contract, on a roster
- `"dead"` — **legacy**, nothing writes it; 27 bios still carry it and are read as roster-exempt (`migrate_dead_type.py` reports them)
- `""` — prospect / unsigned player

### Dead cap

Dead cap is not on the bio. A release writes it to the team's
`{team}-deadcap.csv` (one row per released player, a column per season), so a
player can carry dead money on one team while playing for another, and the
release's ledger entry records it as `details.dead_cap`. A released player's
remaining salary is also kept in his bio's `salaries`. A release sets `type`
back to `""`.

---

## Roster CSVs — `{abbr}-roster.csv`

New format (post-migration):

| Column | Description | Example |
|---|---|---|
| `SLUG` | Player slug | `barnes-scottie` |

All other player data (name, pos, age, ovr, type, salary) is joined from `player-bios.json` and `ovr-history.json` at render time. OVR is **not** stored in the roster CSV — it comes exclusively from `ovr-history.json`. Contract `type` (`"two-way"` etc.) lives in `player-bios.json`, not the roster CSV — transaction handlers that rewrite a roster row write only `SLUG`; any other key is silently dropped on write (`extrasaction="ignore"`).

One file per team: `atl-roster.csv`, `bkn-roster.csv`, … `was-roster.csv`.

---

## Picks CSVs — `{abbr}-picks.csv` and `draft-picks.csv`

| Column | Description | Example |
|---|---|---|
| `YEAR` | Draft year | `2026` |
| `ROUND` | Round | `1st` or `2nd` |
| `TEAM` | Description shown on team page | `Own`, `from NYK`, `SAC/DAL` |
| `TYPE` | Direction | `own` or `acquired` |

`draft-picks.csv` is the permanent picks store (`PICKS_FILE`), seeded into the
conveyance registry. **It is not what the draft board reads** — that page, and
every other consumer reasoning about ownership, goes through `GET /api/picks`,
which resolves the conveyance tree. Its columns:

| Column | Description |
|---|---|
| `ORIG` | Origin team abbreviation (uppercase) — immutable identity, *not* a current party |
| `OWNER` | Flat single-team owner. **Legacy and lossy**: it cannot express a protection band, a swap, or an A→B→C chain, and collapses to one team when the real answer is several. Read `leaves` off `GET /api/picks` instead |
| `PICK` | Pick number (or blank if TBD) |
| `PLAYER` | Slug of player who was drafted (blank until used) |
| `PROTECTED` | Top-N protection number, or blank |
| `SWAP_OWNER` | For swap picks: the other team (same single-value limitation as `OWNER`) |
| `NOTES` | Free-text notes |
| `FROZEN` | Manual freeze flag — blocks the pick from being traded |
| `FROZEN_REASON` | Free-text reason shown beside the freeze |

---

## ovr-history.json

Keyed by player slug. Each value is a list of entries sorted ascending by date.

```json
{
  "adebayo-bam": [
    { "date": "2026-05-19", "ovr": 89 }
  ]
}
```

The most recent entry is the player's current OVR. `GET /api/ovr/current` returns just the latest entry per slug as `{ slug: ovr }`.

---

## transactions.json

Array of transaction objects, newest first.

```json
[
  {
    "id": "6545d971961aa835",
    "type": "sign",
    "date": "2026-04-10",
    "created_by": "Se-Ho Kim",
    "created_at": "2026-05-20T02:20:08Z",
    "description": "",
    "details": { ... }
  }
]
```

See **[transactions.md](transactions.md)** for the `details` shape of each type.

---

## trading-block.json

Keyed by team abbreviation (uppercase). Each value is `{players, picks}`; an older file may hold a bare list of players, which `_normalize_team_block` reads the same way.

```json
{
  "OKC": {
    "players": [
      { "player": "Desmond Bane", "notes": "Looking for younger talent / draft capital",
        "added_at": "2026-10-01", "snoozed_until": "2026-10-15" }
    ],
    "picks": [{ "year": 2027, "round": "1st", "team": "Own", "notes": "" }]
  }
}
```

`added_at` (league date) and `snoozed_until` (optional) are server-set, never taken from a caller: the date is stamped when a player goes on the block and kept through every later save, and the snooze is set by the nudge's "Still available" button. `changed_at` (server-set, also on picks and the motive) is the time a listing went up or its stance or note last changed; it only orders the Discord board. A player taken off and put back is a new listing. Both drive the weekly nudge (`routers/tradeblock_nudge.py`, see CLAUDE.md § "Trading block nudge"). Entries from before the fields existed get a date on the sweep's first run.

## tradeblock-board.json

The live Discord board's state (`routers/tradeblock_board.py`): `{channel, date, messages: {board: {id, hash}}, stale: [{channel, id}], emojis: {team: tag}, emoji_date}`. `date` is the league day it was last posted, `hash` what it last said, `stale` messages still to delete.

## tradeblock-alerts.json

The 24-hour big-name posts (`routers/tradeblock_alerts.py`), keyed `TEAM:slug`: `{seen: {key: stance}, waiting: {key: {at, kind}}, posted: {key: {at, season, times, kind, off?, back?}}, posts: [{id, channel, team, keys, kind, at, hash}]}`. `seen` is everyone listed on the last pass, `posted` when each was last announced and how many times that season (`off`: when he came off while his post was up; `back`: that post has already come back once), `posts` what is up now.

## tradeblock-howto.json

The pinned how-to in the Discord tradeblock channel (`routers/tradeblock_howto.py`): `{channel, id, hash, pinned, pin_tried}`. `id` is null only while the first post is being sent.

## tradeblock-nudges.json

`{team: "YYYY-MM-DD"}` — the date each team was last sent the trading-block nudge, so it goes at most once every 7 days.

---

## trade-exceptions.json

Trade Exceptions (TPEs), rulebook § 4.1a. Keyed by team abbreviation (uppercase); each value is a list of exception objects for that team. Not itself a tradeable asset — stays with the team that banked it.

Creation/consumption is currently manual (`POST`/`PATCH`), ported over from the league's roster/cap spreadsheet — nothing computes a TPE from a trade transaction, and the trade builder does not yet draw one down.

```json
{
  "NYK": [
    {
      "id": "a1b2c3d4e5f6",
      "amount": 4200000,
      "remaining": 4200000,
      "acquired_date": "2026-01-15",
      "expires_date": "2027-01-15",
      "note": "From the Smith-for-Jones trade"
    }
  ]
}
```

`GET` responses add a computed `expired` bool (`expires_date` < today). Endpoints:
- `GET /api/trade-exceptions` — all teams (public)
- `GET /api/trade-exceptions/{team}` — one team's list (public)
- `POST /api/trade-exceptions/{team}` — create; body `{amount, acquired_date?, expires_date?, note?}` (`rosters` role). `expires_date` defaults to `acquired_date + 365 days`.
- `PATCH /api/trade-exceptions/{team}/{id}` — update `remaining`/`expires_date`/`note` (`rosters` role)
- `DELETE /api/trade-exceptions/{team}/{id}` (`rosters` role)

---

## cap-levels.json

Keyed by season string. Used to display cap context on the site.

```json
{
  "25-26": {
    "cap": 154647000,
    "apron1": 195945000,
    "apron2": 207824000
  }
}
```

---

## tokens.json (retired)

There is no tokens file. Each member's bearer token is the `token` field on
their entry in `members.json`; `routers/auth.py` resolves a token by scanning
members, and `load_tokens()` is a compatibility shim over the same data.

---

## Read-only CSVs (generated externally — do not edit)

These are written by the R simulation pipeline and consumed by the front-end. Do not modify them through the API.

| File(s) | Used by |
|---|---|
| `{abbr}-seasons.csv`, `{abbr}-players.csv` | Team pages |
| `player_seasons.csv`, `player_seasons_playoffs.csv`, `player_awards.csv` | Player profiles |
| `standings-history.csv`, `playoff-brackets.csv` | Standings page |
| `game-highs-{p,r,a,s,b,3pm}.csv` | Game highs leaderboards |
| `totals-{p,r,a,s,b,3pm}.csv` | Totals leaderboards |
| `h2h-alltime.csv`, `h2h-owners.csv`, `h2h-playoffs.csv` | Head-to-head page |
| `owner_stats.csv` | Owners page |
| `hof.csv` | Hall of Fame |
| `league-history.csv` | League history |
| `playoff-classics.csv`, `playoff-series-margins.csv` | NBNTV Classics |
