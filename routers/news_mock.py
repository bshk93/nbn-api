"""The mock-draft article type.

A mock draft is an ordinary article with a pick board attached: `mock` holds
the draft year and one row per pick, each naming who picks, the prospect they
take and a short write-up. The body is the intro and may be empty, like a
power-rankings edition, because the board *is* the article.

A pick names its prospect two ways: `slug`, when he has a profile in the
draft class (routers/prospects.py), and the prospect/pos/school text, which
the editor fills from that profile and the author can still change. A pick
with no slug is fine: a mock can name someone nobody has filed yet. The board
is the author's opinion, not league state: nothing here reads or writes picks,
rosters or bios, and the order the editor loads is only a starting point the
author can rearrange.

Pure by design, like routers/news_rankings.py: no FastAPI, no file I/O.
"""
from __future__ import annotations

import re
from typing import Optional

from .constants import VALID_TEAMS

MOCK_TYPE = "mock_draft"

# Two full rounds. A longer board is a typo, not a mock.
MAX_PICKS = 60

# Per-field caps. Generous for a name or school, and a write-up is a paragraph
# or two, not an article of its own.
_LIMITS = {"prospect": 80, "pos": 12, "school": 80, "note": 2000}

_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def is_mock(a: Optional[dict]) -> bool:
    return (a or {}).get("type") == MOCK_TYPE


def scaffold(year: Optional[int]) -> dict:
    """The extra fields a mock-draft article carries, merged in at create."""
    return {"type": MOCK_TYPE, "mock": {"year": _clean_year(year), "picks": []}}


def _clean_year(year) -> Optional[int]:
    if year in (None, ""):
        return None
    try:
        y = int(year)
    except (TypeError, ValueError):
        raise ValueError("year must be a number")
    if not 2020 <= y <= 2100:
        raise ValueError("year must be between 2020 and 2100")
    return y


def _team(value, field: str, n: int) -> str:
    t = str(value or "").strip().upper()
    if t and t not in VALID_TEAMS:
        raise ValueError(f"pick {n}: unknown {field} {t!r}")
    return t


def clean(mock) -> dict:
    """Validate and normalise a board sent by the editor. Raises ValueError.

    Picks are renumbered 1..N in the order sent, so the editor's row order is
    the draft order and a moved row can never leave two picks sharing a number.
    `round` is kept as sent (1 or 2): it is where the author drew the line, and
    deriving it from 30 picks a round would be wrong for a forfeited pick.
    """
    if not isinstance(mock, dict):
        raise ValueError("mock must be an object")
    picks = mock.get("picks") or []
    if not isinstance(picks, list):
        raise ValueError("picks must be a list")
    if len(picks) > MAX_PICKS:
        raise ValueError(f"a mock draft has at most {MAX_PICKS} picks")
    out = []
    for i, p in enumerate(picks, 1):
        if not isinstance(p, dict):
            raise ValueError(f"pick {i} must be an object")
        rnd = p.get("round", 1)
        if rnd not in (1, 2, "1", "2"):
            raise ValueError(f"pick {i}: round must be 1 or 2")
        row = {
            "pick": i,
            "round": int(rnd),
            "team": _team(p.get("team"), "team", i),
            "orig": _team(p.get("orig"), "original team", i),
        }
        for k, cap in _LIMITS.items():
            v = str(p.get(k) or "").strip()
            if len(v) > cap:
                raise ValueError(f"pick {i}: {k} is longer than {cap} characters")
            row[k] = v
        slug = str(p.get("slug") or "").strip()
        if slug and (len(slug) > 80 or not _SLUG.match(slug)):
            raise ValueError(f"pick {i}: bad player slug {slug!r}")
        row["slug"] = slug
        out.append(row)
    out_mock = {"year": _clean_year(mock.get("year")), "picks": out}
    basis = _clean_basis(mock.get("basis"))
    if basis:
        out_mock["basis"] = basis
    return out_mock


_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_OWNER_KEY = re.compile(r"^[12]-[A-Z]{3}$")


def _clean_basis(basis) -> Optional[dict]:
    """The draft order the board was loaded from, so the editor can tell the
    author when standings or pick ownership have moved since: `as_of` (the
    day), `order` (all 30 teams, worst record first) and `owners` (who held
    each slot then, keyed "round-ORIG"). Optional; None clears it."""
    if not basis:
        return None
    if not isinstance(basis, dict):
        raise ValueError("basis must be an object")
    as_of = str(basis.get("as_of") or "")
    if not _DATE.match(as_of):
        raise ValueError("basis.as_of must be YYYY-MM-DD")
    order = [str(t).upper() for t in (basis.get("order") or [])]
    if sorted(order) != sorted(VALID_TEAMS):
        raise ValueError("basis.order must list all 30 teams once")
    owners = basis.get("owners") or {}
    if not isinstance(owners, dict) or len(owners) > 60:
        raise ValueError("basis.owners must be an object of at most 60 picks")
    clean_owners = {}
    for k, v in owners.items():
        v = str(v or "").upper()
        if not _OWNER_KEY.match(str(k)) or k[2:] not in VALID_TEAMS or (v and v not in VALID_TEAMS):
            raise ValueError(f"basis.owners: bad entry {k!r}")
        clean_owners[k] = v
    return {"as_of": as_of, "order": order, "owners": clean_owners}


def filled(a: dict) -> list[dict]:
    """The picks that name a prospect — what the board actually says."""
    return [p for p in ((a.get("mock") or {}).get("picks") or []) if p.get("prospect")]


def teaser(a: dict, n: int = 5) -> str:
    """The top of the board, for a card or a Discord unfurl with no intro."""
    return " · ".join(f"{p['pick']}. {p['team'] or '?'} {p['prospect']}"
                      for p in filled(a)[:n])
