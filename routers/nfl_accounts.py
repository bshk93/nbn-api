"""nbn.today accounts made by the sister NFL league's commissioners.

The NFL site (nfl.nbn.today, Rodney's) signs people in with nbn.today
accounts, and most of its members are NBN members already. For the ones who
aren't, its commissioners can make an account themselves instead of asking an
NBN admin. This is that power, kept narrow:

  * **Create** a member with a name and nothing else: no roles, no tenures.
    The same start as any new member (the NB¥ start grant included), since
    it's one community.
  * **Reset the token** of an account made this way, and only while it still
    has no roles or tenures. Once an NBN admin has given it any, it's an NBN
    account like any other and this can't touch it.

Nothing else: no roles, no other members, no deletes.

Only the NFL site's own service calls this (nbnfl-api, on this box), with the
shared secret in NBNFL_SERVICE_TOKEN; it decides which of its members count
as commissioners. Unset, these endpoints are off. `by` names the commissioner,
for the log and the member record.
"""
from __future__ import annotations

import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from .auth import _drop_sessions_for, _members_lock, load_members, save_members
from .storage import log_write

router = APIRouter()

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._'-]{1,39}$")
DAILY_LIMIT = 25


class AccountCreate(BaseModel):
    name: str
    by: str


class AccountReset(BaseModel):
    by: str


def _require_service(token: Optional[str]) -> None:
    expected = os.environ.get("NBNFL_SERVICE_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=503, detail="NFL account creation is turned off")
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Not the NFL site's service")


def _made_here(member: dict) -> bool:
    return member.get("created_via") == "nbnfl" and not member.get("roles") and not member.get("tenures")


@router.post("/api/nfl-accounts")
def create_account(body: AccountCreate, x_nbnfl_service: Optional[str] = Header(None)):
    _require_service(x_nbnfl_service)
    name = " ".join(body.name.split())
    by = body.by.strip()[:60] or "unknown"
    if not NAME.match(name):
        raise HTTPException(status_code=422, detail="A name is 2 to 40 letters, numbers, spaces or . _ ' -, "
                                                    "starting with a letter or number")
    with _members_lock:
        members = load_members()
        # Names differing only in case would be one person to the NFL site, which
        # matches names without regard to case.
        clash = next((n for n in members if n.casefold() == name.casefold()), None)
        if clash:
            raise HTTPException(status_code=409, detail=f"'{clash}' is already an nbn.today member. "
                                                        "Add them under that name; they can sign in already.")
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        recent = sum(1 for m in members.values() if m.get("created_via") == "nbnfl" and m.get("created_at", "") > since)
        if recent >= DAILY_LIMIT:
            raise HTTPException(status_code=429, detail=f"{DAILY_LIMIT} accounts a day at most. Try again tomorrow.")
        token = secrets.token_hex(32)
        members[name] = {"token": token, "roles": [], "tenures": [], "created_via": "nbnfl",
                         "created_by": by, "created_at": datetime.now(timezone.utc).isoformat()}
        save_members(members)
    from . import wallet
    if not wallet.has_ref(f"start:{name}"):
        wallet.credit(name, wallet.START_GRANT, "start", "Starting NB¥", ref=f"start:{name}", via="nbnfl")
    log_write({"name": f"nbnfl:{by}"}, f"POST nfl-accounts — created {name!r}")
    return {"name": name, "token": token}


@router.post("/api/nfl-accounts/{name}/reset-token")
def reset_token(name: str, body: AccountReset, x_nbnfl_service: Optional[str] = Header(None)):
    _require_service(x_nbnfl_service)
    by = body.by.strip()[:60] or "unknown"
    with _members_lock:
        members = load_members()
        if name not in members:
            raise HTTPException(status_code=404, detail=f"No nbn.today member named '{name}'")
        if not _made_here(members[name]):
            raise HTTPException(status_code=403, detail=f"'{name}' isn't an account the NFL site made, or it now has "
                                                        "NBN roles. Ask an NBN admin to reset it.")
        token = secrets.token_hex(32)
        members[name]["token"] = token
        save_members(members)
    dropped = _drop_sessions_for(name)
    log_write({"name": f"nbnfl:{by}"}, f"POST nfl-accounts/{name}/reset-token ({dropped} sessions dropped)")
    return {"name": name, "token": token}
