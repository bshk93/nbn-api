"""`GET /api/trade-locks` — which players can't be traded today, and why.

Public, read-only. The trade builder (`nbn-today/trade/`) greys these players
out before anyone ticks them; the verdict still comes from
`POST /api/validate/trade`, which runs the same three rules:

| Lock | Rule | Helper (shared with the trade check) |
|---|---|---|
| `extension` | § 4.5 / § 6.2 rule 11: six months from an extension's announcement | `transactions._extension_freeze` |
| `fa_signing` | § 4.5: the later of 90 days after a free-agent signing and Dec 15 | `transactions._fa_signing_window` |
| `conversion` | § 2.2: the earlier of three months after a two-way conversion and Dec 15 | `transactions._conversion_window` |

These helpers are what `_check_extension_trade_restriction`,
`_check_fa_signing_trade_restriction` and
`_check_conversion_trade_restriction` call, so a player listed here is one
those checks refuse on the same date, and no other.

Response: `{"date": "YYYY-MM-DD", "players": {slug: {"until", "reason",
"locks": [{"kind", "until", "since", "rule"}]}}}`. `until` is the first day
the player may be traded (the later of his locks). Only locked players are
listed.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter

from . import transactions as T
from .league_time import league_today_str

router = APIRouter()


def trade_locks(today: Optional[str] = None) -> dict:
    today = today or league_today_str()
    index = T._player_acquisition_index()
    signings = T._fa_signing_dates()
    players: dict[str, dict] = {}

    def add(slug: str, lock: dict) -> None:
        entry = players.setdefault(slug, {"until": "", "reason": "", "locks": []})
        entry["locks"].append(lock)
        if lock["until"] > entry["until"]:
            entry["until"] = lock["until"]

    for slug in index:
        freeze = T._extension_freeze(slug, index)
        if not freeze:
            continue
        announced, until_dt = freeze
        until = until_dt.date().isoformat()
        if today < until:
            add(slug, {"kind": "extension", "since": announced, "until": until, "rule": "§ 4.5"})

    for slug in signings:
        window = T._fa_signing_window(slug, today, signings)
        if not window:
            continue
        signed, _ninety, _dec15, eligible = window
        if today < eligible:
            add(slug, {"kind": "fa_signing", "since": signed, "until": eligible, "rule": "§ 4.5"})

    conversions = T._conversion_dates()
    for slug in conversions:
        window = T._conversion_window(slug, today, conversions)
        if window and today < window[1]:
            add(slug, {"kind": "conversion", "since": window[0], "until": window[1], "rule": "§ 2.2"})

    for entry in players.values():
        entry["locks"].sort(key=lambda l: l["until"])
        last = entry["locks"][-1]
        what = {"extension": "Extended", "conversion": "Converted"}.get(last["kind"], "Signed")
        entry["reason"] = f"{what} {last['since']}, tradeable {entry['until']}"
    return {"date": today, "players": players}


@router.get("/api/trade-locks")
def get_trade_locks():
    return trade_locks()
