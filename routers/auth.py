import io
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import (APIRouter, Cookie, Depends, File, Header, HTTPException,
                     Request, Response, UploadFile)
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .constants import (
    MEMBERS_FILE, VALID_ROLES, VALID_TEAMS, ROLE_IMPLIES,
    MEMBER_SEEN_FILE, AVATARS_DIR, SESSIONS_FILE,
)
from . import audit
from .storage import _load_json, _save_json, log_write
from .league_time import league_today_str

_seen_lock = threading.Lock()
# Held across every load-change-save of members.json, in this module and the
# others that write it, so two saves at once can't drop one of them. Not
# reentrant: nothing called while holding it may take it again.
_members_lock = threading.Lock()
_SEEN_MAX = 20  # max unique values stored per member per field


def client_ip(request: Request) -> Optional[str]:
    """The visitor's address, from the X-Real-IP nginx sets. None without it:
    the peer is then nginx or a local script, and recording 127.0.0.1 once made
    every member and applicant look like the same person (until 2027-01-01).
    Not X-Forwarded-For, which nginx passes through as the visitor sent it."""
    return request.headers.get("x-real-ip") or None


def _record_member_seen(name: str, ip: Optional[str], user_agent: Optional[str],
                         timezone: Optional[str] = None, screen: Optional[str] = None,
                         language: Optional[str] = None):
    # Called on every page load (/api/me), almost always with nothing new, so
    # the file is rewritten only when a value is appended: an unchanged write
    # cost a full rewrite under the lock, and every page load queued on it.
    with _seen_lock:
        seen = _load_json(MEMBER_SEEN_FILE, {})
        # A member's first sighting is always written, even with nothing to
        # record, exactly as before: the file holds an entry for everyone seen.
        changed = name not in seen
        entry = seen.setdefault(name, {})
        for field, value in [
            ("ips", ip), ("user_agents", user_agent),
            ("timezones", timezone), ("screens", screen), ("languages", language),
        ]:
            if not value:
                continue
            lst = entry.setdefault(field, [])
            if value not in lst:
                lst.append(value)
                changed = True
                if len(lst) > _SEEN_MAX:
                    lst.pop(0)
        if changed:
            _save_json(MEMBER_SEEN_FILE, seen)

router = APIRouter()

VALID_MEMBER_POSITIONS = {"owner", "gm", "coach", "none"}


def load_members() -> dict:
    return _load_json(MEMBERS_FILE, {})


def save_members(members: dict):
    _save_json(MEMBERS_FILE, members)


def load_tokens() -> dict:
    """Compatibility shim — reads members.json in the old {hex: {name, roles}} format."""
    return {
        m["token"]: {"name": name, "roles": m.get("roles", [])}
        for name, m in load_members().items()
        if m.get("token")
    }


def _resolve_token(authorization: Optional[str]) -> Optional[dict]:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    hex_token = authorization[7:]
    for name, member in load_members().items():
        if member.get("token") == hex_token:
            return {"name": name, "roles": member.get("roles", [])}
    return None


# ── Browser sessions ─────────────────────────────────────────────────────────
# `localStorage` is per-origin, so a member signed in on nbn.today is a stranger
# on pdc.nbn.today — the reason news.nbn.today was retired back into a path
# instead of solving it. A cookie scoped to `.nbn.today` is sent to every
# subdomain, so signing in once anywhere covers all of them.
#
# What is stored in the cookie is an opaque random id, never the member's token:
# the token would then be readable by anything that could read the cookie and
# could not be revoked short of rotating it, whereas a session row can simply be
# deleted (see `_drop_sessions_for`, called on rotate/revoke/delete).
#
# Spec: nbn-today/docs/pdc-free-agency-spec.md § 3.3.

SESSION_COOKIE = "nbn_session"
# Companion, deliberately non-secret marker. The real cookie is HttpOnly and so
# unreadable by page JS, which would otherwise have no way to tell whether it
# already has a session and would mint a fresh row on every page load.
SESSION_MARKER_COOKIE = "nbn_session_live"
SESSION_COOKIE_DOMAIN = ".nbn.today"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60

_sessions_lock = threading.Lock()


def _cookie_accepted(path: str) -> bool:
    """Cookie auth is what makes CSRF possible at all, so the cookie is honoured
    on a deliberately narrow allowlist rather than API-wide. `SameSite=Lax`
    already blocks cross-site writes, but the real roster/transaction write paths
    (`PUT /api/roster/{team}`, `POST /api/transactions`, `POST /api/self/renounce`)
    keep requiring the `Authorization` header, so their blast radius is zero.

    Widening this later is a one-line change; narrowing it after the fact would
    not be. `POST /api/auth/session` is deliberately *not* on the list — minting
    takes the real token, so a session can never renew itself past its expiry.

    `/api/inbox/*` joined for the same reason `/api/fa/*` did: it's read on
    every page load (the header badge) and its writes are self-scoped
    mark-read actions with zero blast radius, not a place a CSRF'd request
    could move anything of value.
    """
    return path == "/api/auth/me" or path.startswith("/api/fa/") or path.startswith("/api/inbox")


# The hosts whose pages may write with the cookie. `SameSite=Lax` stops other
# sites, but every `*.nbn.today` host is the *same site* as nbn.today, so it
# does nothing against a subdomain. That was fine while we wrote every page on
# every subdomain; it stops being fine the day a subdomain serves code we don't
# (the sister league's site). So a cookie-authenticated write must also come
# from one of these origins. Reads are left alone: a cross-origin page can't
# read the response without CORS, which the API doesn't grant.
COOKIE_WRITE_ORIGINS = frozenset({
    "https://nbn.today",
    "https://www.nbn.today",
    "https://pdc.nbn.today",
    "https://dev.nbn.today",
})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _cookie_origin_ok(request: Request) -> bool:
    """Browsers send `Origin` on every non-GET fetch and form post, same-origin
    included. `Referer` is the fallback for the rare one that strips it; a write
    carrying neither is refused, since only a non-browser client sends that and a
    non-browser client has a token to put in the header."""
    if request.method in _SAFE_METHODS:
        return True
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        m = re.match(r"^(https://[^/]+)", request.headers.get("referer") or "")
        origin = m.group(1) if m else ""
    return origin in COOKIE_WRITE_ORIGINS


def _load_sessions() -> dict:
    return _load_json(SESSIONS_FILE, {})


def _save_sessions(sessions: dict):
    _save_json(SESSIONS_FILE, sessions)


def _reap_expired(sessions: dict, now_iso: str) -> bool:
    """Drop expired rows in place; True if anything went. Expiry is evaluated on
    read rather than by a scheduler — a cron that dies would leave sessions valid
    forever, and the comparison is free."""
    dead = [sid for sid, s in sessions.items() if (s.get("expires_at") or "") <= now_iso]
    for sid in dead:
        del sessions[sid]
    return bool(dead)


def _resolve_session(session_id: Optional[str]) -> Optional[dict]:
    """Map a session id to the same `{name, roles}` shape `_resolve_token` returns.

    Roles are read live from members.json rather than copied onto the session, so
    a role grant or revocation takes effect on the next request instead of at the
    session's 30-day expiry. A member deleted meanwhile resolves to nothing.
    """
    if not session_id:
        return None
    now = datetime.now(timezone.utc).isoformat()
    with _sessions_lock:
        sessions = _load_sessions()
        if _reap_expired(sessions, now):
            _save_sessions(sessions)
        row = sessions.get(session_id)
    if not row:
        return None
    member = load_members().get(row.get("member", ""))
    if member is None:
        return None
    return {"name": row["member"], "roles": member.get("roles", [])}


def _drop_sessions_for(name: str) -> int:
    """Invalidate every browser session belonging to a member. Called wherever a
    member's token stops being theirs — this is what makes the cookie revocable,
    which a raw-token cookie could not have offered."""
    with _sessions_lock:
        sessions = _load_sessions()
        dead = [sid for sid, s in sessions.items() if s.get("member") == name]
        for sid in dead:
            del sessions[sid]
        if dead:
            _save_sessions(sessions)
    return len(dead)


def _set_session_cookies(response: Response, session_id: str):
    common = dict(domain=SESSION_COOKIE_DOMAIN, path="/", secure=True,
                  samesite="lax", max_age=SESSION_TTL_SECONDS)
    response.set_cookie(SESSION_COOKIE, session_id, httponly=True, **common)
    response.set_cookie(SESSION_MARKER_COOKIE, "1", httponly=False, **common)


def _clear_session_cookies(response: Response):
    for name in (SESSION_COOKIE, SESSION_MARKER_COOKIE):
        response.delete_cookie(name, domain=SESSION_COOKIE_DOMAIN, path="/")


def get_token_info(request: Request,
                   authorization: Optional[str] = Header(None),
                   nbn_session: Optional[str] = Cookie(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        # Only reachable where the header path would have 401'd anyway, and only
        # on the `_cookie_accepted` allowlist.
        if _cookie_accepted(request.url.path) and _cookie_origin_ok(request):
            info = _resolve_session(nbn_session)
            if info is not None:
                audit.set_actor(info.get("name", ""))
                return info
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    info = _resolve_token(authorization)
    if info is None:
        # 401, not 403: "who are you" failed. 403 means a real member lacking a
        # role, and pages clear the stored token only on 401 — answering both
        # with 403 signed members out for touching something above their role.
        raise HTTPException(status_code=401, detail="Invalid token")
    # Name the actor for routers/audit.py. This is the one funnel every
    # authenticated request passes through, so it is the only place that needs
    # to know; unauthenticated writes (timers, the relay, CLI scripts) record
    # as "system".
    audit.set_actor(info.get("name", ""))
    return info


def has_role(info: dict, role: str) -> bool:
    roles = set(info.get("roles", []))
    if role in roles:
        return True
    return any(role in ROLE_IMPLIES.get(r, set()) for r in roles)


def require_role(role: str):
    def check(info: dict = Depends(get_token_info)) -> dict:
        if not has_role(info, role) and not has_role(info, "admin"):
            raise HTTPException(status_code=403, detail=f"'{role}' role required")
        return info
    return check


def require_admin(info: dict = Depends(get_token_info)) -> dict:
    if not has_role(info, "admin"):
        raise HTTPException(status_code=403, detail="Admin role required")
    return info


def require_any_role(*roles: str):
    def check(info: dict = Depends(get_token_info)) -> dict:
        if not has_role(info, "admin") and not any(has_role(info, r) for r in roles):
            raise HTTPException(status_code=403, detail=f"One of {list(roles)} role required")
        return info
    return check


FRONT_OFFICE_POSITIONS = ("owner", "gm", "coach")


def is_front_office(info: dict, team: str, today: Optional[str] = None) -> bool:
    """True when this member holds a *current* tenure with `team` in any front-office
    position — owner, GM or coach.

    This gates the self-serve roster moves (options, release, renounce, QOs,
    two-way conversion, pick signing, stash). It was owner-only until 2026-11-01,
    when the league opened those moves to the whole front office.

    Not the same as `has_role(info, team.lower())`: the role is held on the
    member and can outlive a job, while a tenure ends on a date. Positions live
    on tenures, so this reads members.json rather than the token's role list.
    Admin passes, matching every other permission check in this file.
    """
    if has_role(info, "admin"):
        return True
    team = team.upper()
    today = today or league_today_str()
    member = load_members().get(info.get("name", "")) or {}
    for t in member.get("tenures", []):
        if (t.get("team") or "").upper() != team or t.get("position") not in FRONT_OFFICE_POSITIONS:
            continue
        # An open-ended tenure (end: null) is current; a dated one is current
        # only while today still falls inside it.
        if (t.get("start") or "") > today:
            continue
        if t.get("end") and t["end"] < today:
            continue
        return True
    return False


# ── Pydantic models ───────────────────────────────────────────────────────────

class TenureEntry(BaseModel):
    team: str
    start: str
    end: Optional[str] = None
    position: str


class MemberCreate(BaseModel):
    name: str
    roles: list[str] = []
    tenures: list[TenureEntry] = []


class MemberUpdate(BaseModel):
    roles: Optional[list[str]] = None
    tenures: Optional[list[TenureEntry]] = None


class TokenCreate(BaseModel):
    name: str
    roles: list[str]


class TokenUpdate(BaseModel):
    name: Optional[str] = None
    roles: Optional[list[str]] = None


class MemberSelfUpdate(BaseModel):
    dob: Optional[str] = None


# Prices are on the 100-NB¥-per-dollar scale set at the 2026-09 reset.
_COSMETIC_COST = 50.0
_VALID_COLORS = {"#f59e0b", "#ef4444", "#a855f7", "#60a5fa", "#34d399", "#f472b6", "#fb923c", "#2dd4bf"}


class CosmeticsUpdate(BaseModel):
    name_color: Optional[str] = None   # hex from _VALID_COLORS or "" to clear
    status_text: Optional[str] = None  # max 40 chars or "" to clear


_AVATAR_COST = 500.0
_AVATAR_MAX_BYTES = 512 * 1024  # 512 KB
_AVATAR_MAX_PX = 512
_AVATAR_ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp"}


# ── Auth identity ────────────────────────────────────────────────────────────

@router.get("/api/me")
def me(request: Request, info: dict = Depends(get_token_info)):
    name = info.get("name", "")
    if name:
        _record_member_seen(name, client_ip(request), request.headers.get("user-agent"))
    return {"name": name, "roles": info.get("roles", [])}


class MemberSignal(BaseModel):
    timezone: Optional[str] = None
    screen:   Optional[str] = None
    language: Optional[str] = None


@router.post("/api/me/signal")
def post_member_signal(body: MemberSignal, info: dict = Depends(get_token_info)):
    name = info.get("name", "")
    if name:
        _record_member_seen(name, None, None,
                            timezone=body.timezone, screen=body.screen, language=body.language)
    return {"ok": True}


@router.get("/api/auth/me")
def get_me(authorization: Optional[str] = Header(None),
           nbn_session: Optional[str] = Cookie(None)):
    """Returns the current token's member name, roles, and the teams whose
    front office they are on. Always 200 — empty if no/invalid token.

    `owner_of` is computed by the same `is_front_office` the write endpoints gate
    on (the name is older than the rule: it lists every team this member is on
    the front office of, not only teams they own), so the UI can't offer a
    self-serve move the server would then refuse
    (or hide one it would have allowed). It is not itself a permission — every
    write re-checks server-side.

    Accepts the `.nbn.today` session cookie as well as the header, so a page on a
    subdomain with no `localStorage` token can still tell who it is talking to.
    The header wins where both are present.
    """
    info = _resolve_token(authorization) or _resolve_session(nbn_session)
    if not info:
        return {"name": None, "roles": [], "owner_of": []}
    return {
        "name": info["name"],
        "roles": info["roles"],
        "owner_of": sorted(t for t in VALID_TEAMS if is_front_office(info, t)),
    }


# ── Browser session endpoints ─────────────────────────────────────────────────

@router.post("/api/auth/session")
def create_session(request: Request, response: Response,
                   info: dict = Depends(get_token_info)):
    """Mint a `.nbn.today` session cookie for the bearer token presented.

    Bearer-authenticated on purpose (`/api/auth/session` is off the
    `_cookie_accepted` allowlist): a session can never mint its successor, so
    thirty days is a real ceiling rather than a rolling one.
    """
    session_id = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=SESSION_TTL_SECONDS)
    with _sessions_lock:
        sessions = _load_sessions()
        _reap_expired(sessions, now.isoformat())
        sessions[session_id] = {
            "member": info["name"],
            "created_at": now.isoformat(),
            "expires_at": expires.isoformat(),
            # Forensic only — never checked on resolve. A UA string changes on
            # every browser update, so enforcing it would sign people out for
            # no security gain.
            "ua_hint": (request.headers.get("user-agent") or "")[:120],
        }
        _save_sessions(sessions)
    _set_session_cookies(response, session_id)
    log_write(info, "POST auth/session — minted browser session")
    return {"name": info["name"], "roles": info.get("roles", []),
            "expires_at": expires.isoformat()}


@router.post("/api/auth/session/logout")
def end_session(response: Response, nbn_session: Optional[str] = Cookie(None)):
    """Delete the session row and clear both cookies. Deliberately unauthenticated
    — it only ever destroys the caller's own cookie, and requiring auth would make
    an already-dead session impossible to clear."""
    dropped = False
    if nbn_session:
        with _sessions_lock:
            sessions = _load_sessions()
            if sessions.pop(nbn_session, None) is not None:
                _save_sessions(sessions)
                dropped = True
    _clear_session_cookies(response)
    return {"ok": True, "dropped": dropped}


# ── Token management (compatibility shims) ────────────────────────────────────

@router.get("/api/tokens/public")
def list_tokens_public():
    members = load_members()
    return [{"name": name, "roles": m.get("roles", [])} for name, m in members.items()]


@router.get("/api/tokens")
def list_tokens(_: dict = Depends(require_admin)):
    members = load_members()
    return [
        {"token": m.get("token", ""), "name": name, "roles": m.get("roles", [])}
        for name, m in members.items() if m.get("token")
    ]


@router.post("/api/tokens")
def create_token(body: TokenCreate, info: dict = Depends(require_admin)):
    invalid = [r for r in body.roles if r not in VALID_ROLES]
    if invalid:
        raise HTTPException(status_code=422, detail=f"Invalid roles: {invalid}")
    with _members_lock:
        members = load_members()
        if body.name in members:
            if not members[body.name].get("token"):
                members[body.name]["token"] = secrets.token_hex(32)
            members[body.name]["roles"] = body.roles
            token = members[body.name]["token"]
        else:
            token = secrets.token_hex(32)
            members[body.name] = {"token": token, "roles": body.roles, "tenures": []}
        save_members(members)
    log_write(info, f"POST tokens — upserted member {body.name!r} roles={body.roles}")
    return {"token": token, "name": body.name, "roles": body.roles}


@router.patch("/api/tokens/{token}")
def update_token(token: str, body: TokenUpdate, info: dict = Depends(require_admin)):
    with _members_lock:
        members = load_members()
        target = next((name for name, m in members.items() if m.get("token") == token), None)
        if not target:
            raise HTTPException(status_code=404, detail="Token not found")
        if body.roles is not None:
            invalid = [r for r in body.roles if r not in VALID_ROLES]
            if invalid:
                raise HTTPException(status_code=422, detail=f"Invalid roles: {invalid}")
            members[target]["roles"] = body.roles
        save_members(members)
    log_write(info, f"PATCH tokens — updated {target!r} roles={members[target]['roles']}")
    return {"token": token, "name": target, "roles": members[target]["roles"]}


@router.delete("/api/tokens/{token}")
def delete_token(token: str, info: dict = Depends(require_admin)):
    with _members_lock:
        members = load_members()
        target = next((name for name, m in members.items() if m.get("token") == token), None)
        if not target:
            raise HTTPException(status_code=404, detail="Token not found")
        members[target].pop("token", None)
        save_members(members)
    dropped = _drop_sessions_for(target)
    log_write(info, f"DELETE tokens — revoked token for {target!r} ({dropped} sessions dropped)")
    return {"ok": True}


# ── Members ───────────────────────────────────────────────────────────────────

@router.get("/api/members/me")
def get_my_member_info(info: dict = Depends(get_token_info)):
    """Return the authenticated member's own name, roles, current tenure positions, and profile."""
    members = load_members()
    m = members.get(info["name"], {})
    tenures = m.get("tenures", [])
    current_positions = list({
        t["position"] for t in tenures
        if not t.get("end") and t.get("position") and t["position"] != "none"
    })
    avatar_url = f"/api/members/{info['name']}/avatar" if m.get("has_avatar") else None
    # Themes this member may use without owning them — today, their own team's
    # (routers/themes.py). Imported here rather than at module scope because
    # themes.py imports from this file. The picker reads it off this response,
    # which is why the theme catalog itself can stay public and cacheable.
    from .themes import free_theme_ids
    return {"name": info["name"], "roles": info.get("roles", []), "positions": current_positions, "dob": m.get("dob"), "cosmetics": m.get("cosmetics", {}), "free_themes": free_theme_ids(m), "avatar_url": avatar_url}


@router.get("/api/members/public")
def list_members_public():
    members = load_members()
    return [
        {"name": name, "roles": m.get("roles", []), "tenures": m.get("tenures", []), "dob": m.get("dob"), "cosmetics": m.get("cosmetics", {}), "avatar_url": f"/api/members/{name}/avatar" if m.get("has_avatar") else None}
        for name, m in members.items()
    ]


@router.patch("/api/members/me/profile")
def update_my_profile(body: MemberSelfUpdate, info: dict = Depends(get_token_info)):
    if body.dob is not None and body.dob != "":
        if not re.match(r'^\d{4}-\d{2}-\d{2}$', body.dob):
            raise HTTPException(status_code=422, detail="dob must be YYYY-MM-DD or empty string to clear")
    with _members_lock:
        members = load_members()
        name = info["name"]
        if name not in members:
            raise HTTPException(status_code=404, detail="Member not found")
        if body.dob is not None:
            if body.dob == "":
                members[name].pop("dob", None)
            else:
                members[name]["dob"] = body.dob
        save_members(members)
    log_write(info, f"PATCH members/me/profile — {name!r} updated profile")
    return {"dob": members[name].get("dob")}


@router.patch("/api/members/me/cosmetics")
def update_my_cosmetics(body: CosmeticsUpdate, info: dict = Depends(get_token_info)):
    from . import wallet
    wallet.require_enabled("cosmetic")

    name = info["name"]
    if body.name_color is not None and body.name_color != "" and body.name_color not in _VALID_COLORS:
        raise HTTPException(status_code=422, detail=f"Invalid color. Must be one of: {sorted(_VALID_COLORS)}")
    if body.status_text is not None:
        body.status_text = body.status_text.strip()
        if len(body.status_text) > 40:
            raise HTTPException(status_code=422, detail="status_text must be 40 characters or fewer")

    new_balance = wallet.debit(name, _COSMETIC_COST, "cosmetic", "Cosmetics update")

    with _members_lock:
        members = load_members()
        if name not in members:
            raise HTTPException(status_code=404, detail="Member not found")
        cosmetics = members[name].get("cosmetics", {})
        if body.name_color is not None:
            if body.name_color == "":
                cosmetics.pop("name_color", None)
            else:
                cosmetics["name_color"] = body.name_color
        if body.status_text is not None:
            if body.status_text == "":
                cosmetics.pop("status_text", None)
            else:
                cosmetics["status_text"] = body.status_text
        members[name]["cosmetics"] = cosmetics
        save_members(members)
    log_write(info, f"PATCH members/me/cosmetics — {name!r} updated cosmetics")
    return {"cosmetics": cosmetics, "new_balance": new_balance}


@router.post("/api/members/me/avatar")
async def upload_my_avatar(info: dict = Depends(get_token_info), file: UploadFile = File(...)):
    from . import uploads, wallet
    from PIL import Image
    wallet.require_enabled("avatar")

    name = info["name"]
    if file.content_type not in _AVATAR_ALLOWED_TYPES:
        raise HTTPException(status_code=415, detail="Image must be JPEG, PNG, or WebP")

    contents = await file.read()
    if len(contents) > _AVATAR_MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"Image must be {_AVATAR_MAX_BYTES // 1024} KB or smaller")

    try:
        img = uploads.open_image(contents, _AVATAR_MAX_PX).convert("RGB")
        img.thumbnail((_AVATAR_MAX_PX, _AVATAR_MAX_PX), Image.LANCZOS)
    except uploads.TooManyPixels as e:
        raise HTTPException(status_code=413, detail=str(e))
    except Exception:
        raise HTTPException(status_code=422, detail="Could not process image")

    # Before the charge: nobody pays for an avatar that can't be saved.
    if name not in load_members():
        raise HTTPException(status_code=404, detail="Member not found")
    new_balance = wallet.debit(name, _AVATAR_COST, "avatar", "Avatar upload")

    AVATARS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = AVATARS_DIR / f"{name}.jpg"
    img.save(out_path, "JPEG", quality=88, optimize=True)

    with _members_lock:
        members = load_members()
        if name not in members:
            raise HTTPException(status_code=404, detail="Member not found")
        members[name]["has_avatar"] = True
        save_members(members)
    log_write(info, f"POST members/me/avatar — {name!r} uploaded avatar")
    return {"avatar_url": f"/api/members/{name}/avatar", "new_balance": new_balance}


@router.get("/api/members/{name}/avatar")
def get_member_avatar(name: str):
    path = AVATARS_DIR / f"{name}.jpg"
    if not path.exists():
        raise HTTPException(status_code=404, detail="No avatar set")
    return FileResponse(str(path), media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=3600"})


@router.get("/api/members")
def list_members_admin(info: dict = Depends(require_admin)):
    members = load_members()
    return [
        {"name": name, "token": m.get("token"), "roles": m.get("roles", []), "tenures": m.get("tenures", []), "cosmetics": m.get("cosmetics", {}), "avatar_url": f"/api/members/{name}/avatar" if m.get("has_avatar") else None}
        for name, m in members.items()
    ]


@router.post("/api/members")
def create_member(body: MemberCreate, info: dict = Depends(require_admin)):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name cannot be empty")
    with _members_lock:
        members = load_members()
        if name in members:
            raise HTTPException(status_code=409, detail=f"Member '{name}' already exists")
        invalid = [r for r in body.roles if r not in VALID_ROLES]
        if invalid:
            raise HTTPException(status_code=422, detail=f"Invalid roles: {invalid}")
        for t in body.tenures:
            if t.team.upper() not in VALID_TEAMS:
                raise HTTPException(status_code=422, detail=f"Invalid team: {t.team}")
            if t.position not in VALID_MEMBER_POSITIONS:
                raise HTTPException(status_code=422, detail=f"Invalid position: {t.position}")
        token = secrets.token_hex(32)
        members[name] = {"token": token, "roles": body.roles, "tenures": [t.model_dump() for t in body.tenures]}
        save_members(members)
    # Every member starts with one stream game's worth. A real ledger line,
    # not a default — see routers/wallet.py.
    from . import wallet
    if not wallet.has_ref(f"start:{name}"):
        wallet.credit(name, wallet.START_GRANT, "start", "Starting NB¥", ref=f"start:{name}")
    log_write(info, f"POST members — created {name!r} roles={body.roles}")
    return {"name": name, "token": token, "roles": body.roles, "tenures": members[name]["tenures"]}


@router.patch("/api/members/{name}")
def update_member(name: str, body: MemberUpdate, info: dict = Depends(get_token_info)):
    is_admin = has_role(info, "admin")
    is_bod   = has_role(info, "bod")
    if not is_admin and not is_bod:
        raise HTTPException(status_code=403, detail="'bod' role required")
    if body.roles is not None and not is_admin:
        raise HTTPException(status_code=403, detail="Only admin can update roles")
    with _members_lock:
        members = load_members()
        if name not in members:
            raise HTTPException(status_code=404, detail=f"Member '{name}' not found")
        member = members[name]
        roles_changed = False
        tenures_changed = False
        if body.roles is not None:
            invalid = [r for r in body.roles if r not in VALID_ROLES]
            if invalid:
                raise HTTPException(status_code=422, detail=f"Invalid roles: {invalid}")
            roles_changed = member.get("roles", []) != body.roles
            member["roles"] = body.roles
        if body.tenures is not None:
            for t in body.tenures:
                if t.team.upper() not in VALID_TEAMS:
                    raise HTTPException(status_code=422, detail=f"Invalid team: {t.team}")
                if t.position not in VALID_MEMBER_POSITIONS:
                    raise HTTPException(status_code=422, detail=f"Invalid position: {t.position}")
            new_tenures = [t.model_dump() for t in body.tenures]
            tenures_changed = member.get("tenures", []) != new_tenures
            member["tenures"] = new_tenures
        members[name] = member
        save_members(members)
    log_write(info, f"PATCH members — updated {name!r}")
    # Local import: inbox.py imports get_token_info from this module at load
    # time, so importing it back at module scope here would be circular.
    if name != info["name"] and (roles_changed or tenures_changed):
        from . import inbox
        if roles_changed:
            inbox.notify_member(name, f"Your roles were updated: {', '.join(member.get('roles', [])) or '(none)'}",
                                link="/members")
        if tenures_changed:
            inbox.notify_member(name, "Your team tenure was updated", link="/members")
    return {"name": name, "roles": member.get("roles", []), "tenures": member.get("tenures", [])}


@router.post("/api/members/{name}/rotate-token")
def rotate_member_token(name: str, info: dict = Depends(require_admin)):
    with _members_lock:
        members = load_members()
        if name not in members:
            raise HTTPException(status_code=404, detail=f"Member '{name}' not found")
        new_token = secrets.token_hex(32)
        members[name]["token"] = new_token
        save_members(members)
    # Rotation exists to cut off whoever had the old token; a surviving session
    # cookie would leave them signed in for another 30 days.
    dropped = _drop_sessions_for(name)
    log_write(info, f"POST members/{name}/rotate-token ({dropped} sessions dropped)")
    return {"name": name, "token": new_token}


@router.delete("/api/members/{name}")
def delete_member(name: str, info: dict = Depends(require_admin)):
    with _members_lock:
        members = load_members()
        if name not in members:
            raise HTTPException(status_code=404, detail=f"Member '{name}' not found")
        del members[name]
        save_members(members)
    dropped = _drop_sessions_for(name)
    log_write(info, f"DELETE members — removed {name!r} ({dropped} sessions dropped)")
    return {"ok": True}
