"""Draft prospects: players in a coming draft class who haven't been drafted.

A prospect is an ordinary player bio, not a new type. The draft class has
always been "bios with `draft_year` set to that draft": it is what the live
draft board's Best Available pool and team queues read (routers/draft.py), and
what /transactions offers for a pick signing. So a prospect added here is
already on the board on draft night, with nothing to copy over.

What this module adds is the rule for *when* such a bio is a prospect, so the
rest of the site can stop treating him as a teamless free agent: until his
draft is over, a college or overseas player can't be signed (`is_prospect`,
read by the free-agent pool and the signing validator). After the draft, an
undrafted one is a free agent like anyone else, as in the NBA.

Any signed-in member may add or edit a prospect, because mock-draft authors
need to (routers/news_mock.py). The fence is what can be touched: only bios
that are still prospects, and only the scouting fields. No contract, team,
pick, type or salary field is reachable from here; those stay with `rosters`
through PUT /api/players.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from .auth import get_token_info
from .constants import _txn_lock
from .league_time import league_today_str
from .players import (VALID_POSITIONS, PlayerBio, _build_team_map, _display_name, _freeze,
                      load_player_bios, save_player_bios)
from .season_calendar import draft_days
from .storage import log_write

router = APIRouter()

# How far ahead a prospect can be filed: this draft and the next two.
YEARS_AHEAD = 2

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ── The rule ──────────────────────────────────────────────────────────────────

def draft_over_after(year: int) -> str:
    """The last day of `year`'s draft, YYYY-MM-DD. The league calendar's
    draft days when they are set for that season, else June 30, which is
    after every NBA draft date."""
    season = f"{(year - 1) % 100:02d}-{year % 100:02d}"
    days = draft_days(season)
    return max(days) if days else f"{year}-06-30"


def upcoming_draft_year(today: Optional[str] = None) -> int:
    """The next draft that hasn't finished as of `today`."""
    today = today or league_today_str()
    y = int(today[:4])
    return y if today <= draft_over_after(y) else y + 1


def is_prospect(slug: str, bio: dict, team_map: dict, today: Optional[str] = None) -> bool:
    """Whether this bio is a not-yet-drafted member of a draft class still to
    come. Anyone with a pick, a team, a type, a salary or a retirement is not."""
    year = bio.get("draft_year")
    if not year or bio.get("draft_pick") or bio.get("retired") or bio.get("type"):
        return False
    if slug in team_map or bio.get("salaries") or bio.get("contracts"):
        return False
    try:
        year = int(year)
    except (TypeError, ValueError):
        return False
    return (today or league_today_str()) <= draft_over_after(year)


def _card(slug: str, bio: dict) -> dict:
    """The fields a mock-draft editor shows and fills from."""
    return {
        "slug": slug,
        "name": _display_name(bio.get("name", "")),
        "pos": bio.get("pos") or [],
        "college": bio.get("college", ""),
        "country": bio.get("country", ""),
        "dob": bio.get("dob", ""),
        "height": bio.get("height", ""),
        "weight": bio.get("weight"),
        "wingspan": bio.get("wingspan", ""),
        "photo_url": bio.get("photo_url", ""),
        "draft_year": bio.get("draft_year"),
    }


# ── Input ─────────────────────────────────────────────────────────────────────

class ProspectFields(BaseModel):
    pos: Optional[list[str]] = None
    college: Optional[str] = None
    country: Optional[str] = None
    dob: Optional[str] = None
    height: Optional[str] = None
    weight: Optional[int] = None
    wingspan: Optional[str] = None
    photo_url: Optional[str] = None


class ProspectCreate(ProspectFields):
    first: str
    last: str
    draft_year: Optional[int] = None


class ProspectPatch(ProspectFields):
    first: Optional[str] = None
    last: Optional[str] = None


def _canonical_name(first: str, last: str) -> str:
    first, last = (first or "").strip(), (last or "").strip()
    if not first or not last:
        raise HTTPException(status_code=422, detail="first and last name are required")
    if len(first) > 40 or len(last) > 40:
        raise HTTPException(status_code=422, detail="name is too long")
    return f"{last.upper()}, {first.upper()}"


# Letters NFKD doesn't take apart into a base letter and an accent.
_FOLD = str.maketrans({"Đ": "D", "đ": "d", "Ø": "O", "ø": "o", "Ł": "L", "ł": "l",
                       "ß": "ss", "Æ": "AE", "æ": "ae", "Œ": "OE", "œ": "oe", "Þ": "Th", "þ": "th"})


def _slug_for(first: str, last: str) -> str:
    raw = f"{last}-{first}".translate(_FOLD)
    ascii_ = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_.lower()).strip("-")
    if not slug:
        raise HTTPException(status_code=422, detail="name has no letters to make a slug from")
    return slug


def _apply_fields(bio: dict, body: ProspectFields) -> None:
    """Copy the scouting fields that were sent, checked."""
    if body.pos is not None:
        bad = [p for p in body.pos if p not in VALID_POSITIONS]
        if bad:
            raise HTTPException(status_code=422, detail=f"Invalid positions: {bad}")
        bio["pos"] = list(dict.fromkeys(body.pos))[:2]
    for k, cap in (("college", 80), ("country", 60), ("height", 12), ("wingspan", 12)):
        v = getattr(body, k)
        if v is not None:
            v = v.strip()
            if len(v) > cap:
                raise HTTPException(status_code=422, detail=f"{k} is longer than {cap} characters")
            bio[k] = v
    if body.dob is not None:
        dob = body.dob.strip()
        if dob:
            try:
                if not _DATE.match(dob):
                    raise ValueError
                date.fromisoformat(dob)
            except ValueError:
                raise HTTPException(status_code=422, detail="dob must be YYYY-MM-DD")
        bio["dob"] = dob
    if body.weight is not None:
        if not 100 <= body.weight <= 400:
            raise HTTPException(status_code=422, detail="weight must be 100 to 400 lb")
        bio["weight"] = body.weight
    if body.photo_url is not None:
        url = body.photo_url.strip()
        if url and (not url.startswith("https://") or len(url) > 500):
            raise HTTPException(status_code=422, detail="photo_url must be an https link")
        bio["photo_url"] = url


# ── Routes ────────────────────────────────────────────────────────────────────

@router.get("/api/prospects")
def list_prospects(year: Optional[int] = Query(None)):
    """One draft class's undrafted prospects, by name. Defaults to the next draft."""
    today = league_today_str()
    year = year or upcoming_draft_year(today)
    bios, team_map = load_player_bios(), _build_team_map()
    out = [_card(s, b) for s, b in bios.items()
           if b.get("draft_year") == year and is_prospect(s, b, team_map, today)]
    out.sort(key=lambda c: (bios[c["slug"]].get("name") or ""))
    return {"year": year, "prospects": out}


@router.post("/api/prospects")
def create_prospect(body: ProspectCreate, info: dict = Depends(get_token_info)):
    today = league_today_str()
    first_year = upcoming_draft_year(today)
    year = body.draft_year or first_year
    if not first_year <= year <= first_year + YEARS_AHEAD:
        raise HTTPException(status_code=422,
                            detail=f"draft_year must be {first_year} to {first_year + YEARS_AHEAD}")
    name = _canonical_name(body.first, body.last)
    slug = _slug_for(body.first, body.last)
    with _txn_lock:
        bios = load_player_bios()
        if slug in bios:
            raise HTTPException(status_code=409,
                                detail=f"{_display_name(bios[slug].get('name', ''))} already has a profile ({slug})")
        bio = PlayerBio(name=name, draft_year=year).model_dump()
        _apply_fields(bio, body)
        # Same seed create_player gives a new player: his positions frozen
        # from what was entered until 2K rates him.
        _freeze(slug, bio, None, None, "initial", today)
        bios[slug] = bio
        save_player_bios(bios)
    log_write(info, f"POST prospects — created {slug!r} ({name}, {year} draft)")
    return _card(slug, bio)


@router.patch("/api/prospects/{slug}")
def patch_prospect(slug: str, body: ProspectPatch, info: dict = Depends(get_token_info)):
    with _txn_lock:
        bios = load_player_bios()
        bio = bios.get(slug)
        if bio is None:
            raise HTTPException(status_code=404, detail="No such player")
        if not is_prospect(slug, bio, _build_team_map()):
            raise HTTPException(status_code=403,
                                detail="Only an undrafted prospect can be edited here")
        if body.first is not None or body.last is not None:
            cur_last, _, cur_first = (bio.get("name") or "").partition(", ")
            bio["name"] = _canonical_name(body.first if body.first is not None else cur_first.title(),
                                          body.last if body.last is not None else cur_last.title())
        had_pos = list(bio.get("pos") or [])
        _apply_fields(bio, body)
        if body.pos is not None and bio["pos"] != had_pos:
            _freeze(slug, bio, None, None, "initial", league_today_str())
        save_player_bios(bios)
    log_write(info, f"PATCH prospects/{slug}")
    return _card(slug, bio)
