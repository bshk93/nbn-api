"""Which teams are hiring: a GM, a coach, or both.

A team's front office marks it from the Staffing tab on its team page (Front
Office), with an optional note for whoever might apply. It is a notice only:
it hires no one and changes no member's tenure (that is `PATCH /api/members`).

    GET /api/staffing          public, {"ATL": {gm, coach, note, updated_at}, ...}
                               only teams with an opening are listed
    PUT /api/staffing/{team}   team role or admin, body {gm, coach, note};
                               nothing open clears the team

Stored in `staffing.json` in the data directory.
"""
from __future__ import annotations

import threading

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .auth import get_token_info, has_role
from .constants import DATA_DIR, VALID_TEAMS
from .league_time import league_today_str
from .storage import _load_json, _save_json, log_write

router = APIRouter()

STAFFING_FILE = DATA_DIR / "staffing.json"
NOTE_MAX = 300
_lock = threading.Lock()


def load_staffing() -> dict:
    return _load_json(STAFFING_FILE, {})


def save_staffing(data: dict) -> None:
    _save_json(STAFFING_FILE, data)


class StaffingIn(BaseModel):
    gm: bool = False
    coach: bool = False
    note: str = ""


@router.get("/api/staffing")
def get_staffing():
    return load_staffing()


@router.put("/api/staffing/{team}")
def put_staffing(team: str, body: StaffingIn, info: dict = Depends(get_token_info)):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    if not has_role(info, team.lower()) and not has_role(info, "admin"):
        raise HTTPException(status_code=403, detail=f"'{team.lower()}' role required")
    # A note with no opening says nothing, so it goes with the opening.
    note = " ".join(body.note.split())[:NOTE_MAX] if (body.gm or body.coach) else ""
    with _lock:
        data = load_staffing()
        if body.gm or body.coach:
            old = data.get(team) or {}
            same = (old.get("gm"), old.get("coach"), old.get("note")) == (body.gm, body.coach, note)
            data[team] = {"gm": body.gm, "coach": body.coach, "note": note,
                          "updated_at": old.get("updated_at") if same and old.get("updated_at") else league_today_str()}
        else:
            data.pop(team, None)
        save_staffing(data)
    log_write(info, f"PUT staffing/{team} — gm={body.gm} coach={body.coach}")
    return {"ok": True, "staffing": data.get(team)}
