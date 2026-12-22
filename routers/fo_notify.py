"""Front office notifications: a team's own feed in its private Discord thread.

Each team picks a level per option (off / post / post and ping) on
`/teams/notifications/`. The options and their wording are in `fo_messages`,
the threads and who is in them in `fo_channels`, the once-a-day jobs in `fo_jobs`, the
buttons in `fo_buttons`. This file holds the settings, the outbox and the
thread that sends it.

**`emit()` never sends.** It writes one small file to `fo-outbox/`, and the
API's ticker thread posts it a few seconds later. So a slow or broken Discord
can't fail or delay the trade, waiver or ballot being reported, and the sweep
scripts, which run in their own processes, use the same path.

**Nothing happens until `enable()`**, which only `main.py`'s lifespan and the
two sweep scripts call, and only for a real run. Tests import the routers that
call `emit()` without starting the server, and must never write to the live
outbox.

The settings are read again at delivery, so switching an option off also stops
what was already waiting.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import discord_transport, fo_channels, fo_messages
from .auth import get_token_info, has_role, load_members, require_admin
from .constants import DATA_DIR, TEAM_NAMES, VALID_TEAMS, logger
from .fo_messages import EVENTS, GROUPS, LEVELS
from .league_time import league_now
from .storage import _atomic_write, _load_json, _load_json_shared, _save_json, log_write

router = APIRouter()

SETTINGS_FILE = DATA_DIR / "fo-notifications.json"
STATE_FILE = DATA_DIR / "fo-notify-state.json"
OUTBOX_DIR = DATA_DIR / "fo-outbox"
SITE = "https://nbn.today"

COLOR = 0x5865F2
COLOR_ACTION = 0xFBBF24

TICK_SECONDS = 5
MAX_AGE = 24 * 3600        # a message this old is stale news: drop it
QUIET_MAX_AGE = 36 * 3600  # room for one held overnight
RETRY_SECONDS = 300
MAX_TRIES = 4
MAX_BURST, BURST_WINDOW = 30, 900

QUIET_FROM, QUIET_TO = 23, 8   # ET
# These are only useful at the moment they happen.
QUIET_EXEMPT = {"game_live", "lineup", "entered_2k"}
MAX_WATCHLIST = 50

_enabled = False
_lock = threading.RLock()      # settings and state files
_thread_lock = threading.Lock()
_thread_started = False
_later: list[Callable[[], None]] = []
_later_lock = threading.Lock()


def enable() -> None:
    global _enabled
    _enabled = True


def active() -> bool:
    return bool(_enabled and discord_transport.DISCORD_BOT_TOKEN)


# ── Settings ──────────────────────────────────────────────────────────────────

def load_settings() -> dict:
    return _load_json(SETTINGS_FILE, {})


def level(team: str, event: str, settings: Optional[dict] = None) -> str:
    settings = load_settings() if settings is None else settings
    got = ((settings.get(team) or {}).get("levels") or {}).get(event)
    return got if got in LEVELS else EVENTS[event]["default"]


def wants(team: str, event: str, settings: Optional[dict] = None) -> bool:
    return level(team, event, settings) != "off"


def teams_wanting(event: str) -> list[str]:
    """Teams with this option on and a thread to post it in."""
    if not active():
        return []
    settings, channels = load_settings(), fo_channels.load()
    return [t for t in sorted(VALID_TEAMS) if wants(t, event, settings) and fo_channels.channel_id(t, channels)]


def watchlist(team: str) -> list[str]:
    return list((load_settings().get(team) or {}).get("watchlist") or [])


def front_office(team: str) -> list[dict]:
    """Members holding this team's role itself. Admins hold every permission,
    but they aren't in every team's front office and must not be pinged there."""
    off = (load_settings().get(team) or {}).get("members") or {}
    return [{"name": name, "discord_id": str(m.get("discord_id") or ""), "ping": off.get(name, True) is not False}
            for name, m in sorted(load_members().items(), key=lambda kv: kv[0].lower())
            if team.lower() in (m.get("roles") or [])]


# ── State (what has been seen, sent, and run). API process only. ──────────────

def with_state(fn: Callable[[dict], object]):
    """Run `fn(state)` under the lock and save what it changed."""
    with _lock:
        state = _load_json(STATE_FILE, {})
        before = json.dumps(state, sort_keys=True)
        out = fn(state)
        if json.dumps(state, sort_keys=True) != before:
            _save_json(STATE_FILE, state)
        return out


# ── Outbox ────────────────────────────────────────────────────────────────────

def emit(team: str, event: str, message: dict, *, ref: str = "", gap: int = 0,
         again: Optional[dict] = None) -> bool:
    """Queue one message for a team's thread. Never raises.

    `ref` names the thing the message is about, so `drop(ref)` can pull it when
    it stops mattering. `gap` holds a `ref` to one message per that many
    seconds; while one is waiting, a second replaces it with `again`.
    """
    try:
        if not active():
            return False
        team = team.upper()
        if team not in VALID_TEAMS or not wants(team, event) or not fo_channels.channel_id(team):
            return False
        if gap and ref:
            waiting = [p for p, item in _pending() if item.get("ref") == ref and item.get("team") == team]
            if waiting:
                _edit(waiting[0], msg=again or message)
                return True
        item = {"team": team, "event": event, "msg": message, "ref": ref, "gap": gap,
                "at": time.time(), "tries": 0, "not_before": 0}
        if not OUTBOX_DIR.exists():
            OUTBOX_DIR.mkdir(exist_ok=True)
            # Out of the data backup: files that come and go trip its mass-delete guard.
            _atomic_write(OUTBOX_DIR / ".gitignore", "*\n")
        _atomic_write(OUTBOX_DIR / f"{time.time_ns()}-{secrets.token_hex(3)}.json", json.dumps(item))
        return True
    except Exception as exc:
        logger.warning("fo_notify: could not queue %s for %s: %s", event, team, exc)
        return False


def drop(ref: str, team: Optional[str] = None) -> None:
    """Forget waiting messages about `ref`. Never raises."""
    try:
        if not active():
            return
        for path, item in _pending():
            if item.get("ref") == ref and (team is None or item.get("team") == team):
                path.unlink(missing_ok=True)
    except Exception as exc:
        logger.warning("fo_notify: could not drop %s: %s", ref, exc)


def later(fn: Callable[[], None]) -> None:
    """Run `fn` on the ticker thread: for a hook that needs real work to build
    its message and sits on a request."""
    if active():
        with _later_lock:
            _later.append(fn)


def _pending() -> list[tuple]:
    out = []
    if not OUTBOX_DIR.exists():
        return out
    for path in sorted(OUTBOX_DIR.glob("*.json")):
        try:
            out.append((path, json.loads(path.read_text())))
        except FileNotFoundError:
            continue
        except ValueError:
            path.unlink(missing_ok=True)
    return out


def _edit(path, **fields) -> None:
    try:
        item = json.loads(path.read_text())
    except FileNotFoundError:
        return
    _atomic_write(path, json.dumps({**item, **fields}))


def _quiet_until(now: datetime) -> Optional[float]:
    """When quiet hours end, or None outside them."""
    if QUIET_TO <= now.hour < QUIET_FROM:
        return None
    end = now.replace(hour=QUIET_TO, minute=0, second=0, microsecond=0)
    if now.hour >= QUIET_FROM:
        end += timedelta(days=1)
    return end.timestamp()


def drain(now: Optional[float] = None) -> int:
    """Send what is due. Returns how many Discord took."""
    pending = _pending()
    if not pending:
        return 0
    now = time.time() if now is None else now
    settings, channels, sent = load_settings(), fo_channels.load(), 0
    held = _quiet_until(league_now())
    last = with_state(lambda s: dict(s.get("last") or {}))
    for path, item in pending:
        team, event = item.get("team"), item.get("event")
        if event not in EVENTS or team not in VALID_TEAMS:
            path.unlink(missing_ok=True)
            continue
        if now < item.get("not_before", 0):
            continue
        lvl, channel = level(team, event, settings), fo_channels.channel_id(team, channels)
        if lvl == "off" or not channel or now - item["at"] > (QUIET_MAX_AGE if item.get("held") else MAX_AGE):
            path.unlink(missing_ok=True)
            continue
        if fo_channels.held(team, channels):   # a former member can still read it
            continue
        if held and lvl == "ping" and event not in QUIET_EXEMPT and (settings.get(team) or {}).get("quiet", True):
            _edit(path, not_before=held, held=True)
            continue
        key = f"{team}|{item.get('ref')}"
        if item.get("gap") and now - last.get(key, 0) < item["gap"]:
            _edit(path, not_before=last[key] + item["gap"])
            continue
        if not path.exists():      # dropped or acted on while this loop ran
            continue
        if discord_transport.send_now(channel, render(team, item["msg"], ping=lvl == "ping"),
                                      max_burst=MAX_BURST, burst_window=BURST_WINDOW):
            path.unlink(missing_ok=True)
            sent += 1
            if item.get("gap"):
                last[key] = now
            _record(team, None, key if item.get("gap") else None, now)
            continue
        fo_channels.recheck(team)
        if item["tries"] + 1 >= MAX_TRIES:
            path.unlink(missing_ok=True)
            _record(team, "Discord refused the last message.", None, now)
        else:
            _edit(path, tries=item["tries"] + 1, not_before=now + RETRY_SECONDS)
    return sent


def _record(team: str, error: Optional[str], key: Optional[str], now: float) -> None:
    def write(state):
        errors = state.setdefault("errors", {})
        if error:
            errors[team] = {"message": error, "at": datetime.fromtimestamp(now).isoformat(timespec="seconds")}
        else:
            errors.pop(team, None)
        if key:
            state["last"] = {k: v for k, v in (state.get("last") or {}).items() if now - v < 86400}
            state["last"][key] = now
    with_state(write)


# ── Rendering ─────────────────────────────────────────────────────────────────

def _url(link: str) -> str:
    return link if link.startswith("http") else f"{SITE}{link}"


def components(message: dict, *, disabled: bool = False) -> list[dict]:
    rows = [[{"type": 2, "style": b["style"], "label": b["label"], "custom_id": b["custom_id"],
              **({"disabled": True} if disabled else {})} for b in row] for row in message.get("buttons") or []]
    if message.get("link"):
        link = {"type": 2, "style": 5, "label": message["link_label"], "url": _url(message["link"])}
        if len(rows) == 1 and len(rows[0]) < 5:
            rows[0].append(link)
        elif len(rows) < 5:
            rows.append([link])
    return [{"type": 1, "components": r} for r in rows]


def render(team: str, message: dict, *, ping: bool = False, test: bool = False) -> dict:
    ids = [m["discord_id"] for m in front_office(team) if m["ping"] and m["discord_id"]] if ping and not test else []
    embed = {"title": message["title"][:256], "description": message["body"][:4000],
             "color": COLOR_ACTION if message.get("buttons") else COLOR}
    if message.get("link"):
        embed["url"] = _url(message["link"])
    payload = {"embeds": [embed], "allowed_mentions": {"parse": [], "users": ids[:100]}}
    if test:
        payload["content"] = "**Test message.** This is an example; nothing really happened and the buttons are off."
    elif ids:
        payload["content"] = " ".join(f"<@{i}>" for i in ids)
    rows = components(message, disabled=test)
    if rows:
        payload["components"] = rows
    return payload


# ── The ticker ────────────────────────────────────────────────────────────────

def start_fo_notify() -> None:
    """Start the sending thread. Called once, from the lifespan."""
    global _thread_started
    if not active():
        return
    with _thread_lock:
        if _thread_started:
            return
        _thread_started = True
    threading.Thread(target=_run, daemon=True, name="fo-notify").start()


def _run() -> None:
    from . import fo_jobs
    next_minute = 0.0
    while True:
        try:
            with _later_lock:
                work, _later[:] = list(_later), []
            for fn in work:
                try:
                    fn()
                except Exception as exc:
                    logger.warning("fo_notify: a queued job failed: %s", exc)
            if time.time() >= next_minute:
                next_minute = time.time() + 60
                fo_channels.sync()
                fo_jobs.tick()
            if _pending():
                fo_channels.sync()      # who may read it, as of right now
                drain()
        except Exception as exc:      # the thread dying would silently end every notification
            logger.warning("fo_notify: tick failed: %s", exc)
        time.sleep(TICK_SECONDS)


# ── Endpoints ─────────────────────────────────────────────────────────────────

class SettingsUpdate(BaseModel):
    """Only what is sent changes."""
    levels: Optional[dict[str, str]] = None
    members: Optional[dict[str, bool]] = None
    watchlist: Optional[list[str]] = None
    quiet: Optional[bool] = None


class TestBody(BaseModel):
    event: str


def _team_for(info: dict, team: str) -> str:
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail=f"Unknown team '{team}'")
    if not (has_role(info, team.lower()) or has_role(info, "admin")):
        raise HTTPException(status_code=403, detail=f"Only {team}'s front office can see or change this.")
    return team


def _view(team: str) -> dict:
    from .discord_notify import _player_name
    settings = load_settings()
    mine = settings.get(team) or {}
    bios = _load_json_shared(DATA_DIR / "player-bios.json", {}) if mine.get("watchlist") else {}
    inside = fo_channels.in_thread(team)
    error = (_load_json(STATE_FILE, {}).get("errors") or {}).get(team)
    return {
        "team": team,
        "team_name": TEAM_NAMES[team],
        "thread": {**fo_channels.status(team), "last_error": error},
        "groups": GROUPS,
        "events": [{"id": e["id"], "group": e["group"], "label": e["label"], "default": e["default"],
                    "level": level(team, e["id"], settings), "example": _public(e["example"](team))}
                   for e in EVENTS.values()],
        "members": [{"name": m["name"], "linked": bool(m["discord_id"]), "ping": m["ping"],
                     "in_thread": m["discord_id"] in inside}
                    for m in front_office(team)],
        "watchlist": [{"slug": s, "name": _player_name(s, bios)} for s in mine.get("watchlist") or []],
        "quiet": mine.get("quiet", True),
        "updated_at": mine.get("updated_at"),
        "updated_by": mine.get("updated_by"),
    }


def _public(message: dict) -> dict:
    return {"title": message["title"], "body": message["body"],
            "link_label": message["link_label"] if message.get("link") else None,
            "buttons": [[{"label": b["label"], "style": "danger" if b["style"] == fo_messages.RED else "success"}
                         for b in row] for row in message["buttons"]]}


@router.get("/api/fo-notifications")
def list_threads(info: dict = Depends(require_admin)):
    return {"teams": {t: fo_channels.status(t) for t in sorted(VALID_TEAMS)}}


@router.get("/api/fo-notifications/{team}")
def get_settings(team: str, info: dict = Depends(get_token_info)):
    return _view(_team_for(info, team))


@router.put("/api/fo-notifications/{team}")
def put_settings(team: str, body: SettingsUpdate, info: dict = Depends(get_token_info)):
    team = _team_for(info, team)
    for eid, lvl in (body.levels or {}).items():
        if eid not in EVENTS:
            raise HTTPException(status_code=422, detail=f"Unknown notification '{eid}'")
        if lvl not in LEVELS:
            raise HTTPException(status_code=422, detail=f"Level must be one of {', '.join(LEVELS)}")
    if body.members:
        unknown = set(body.members) - {m["name"] for m in front_office(team)}
        if unknown:
            raise HTTPException(status_code=422, detail=f"Not in {team}'s front office: {', '.join(sorted(unknown))}")
    slugs = None
    if body.watchlist is not None:
        slugs = list(dict.fromkeys(body.watchlist))
        if len(slugs) > MAX_WATCHLIST:
            raise HTTPException(status_code=422, detail=f"A watchlist holds at most {MAX_WATCHLIST} players.")
        bios = _load_json_shared(DATA_DIR / "player-bios.json", {})
        bad = [s for s in slugs if s not in bios]
        if bad:
            raise HTTPException(status_code=422, detail=f"Unknown player: {', '.join(bad)}")
    with _lock:
        settings = load_settings()
        mine = settings.setdefault(team, {})
        if body.levels:
            mine.setdefault("levels", {}).update(body.levels)
        if body.members:
            mine.setdefault("members", {}).update(body.members)
        if slugs is not None:
            mine["watchlist"] = slugs
        if body.quiet is not None:
            mine["quiet"] = body.quiet
        mine["updated_at"] = league_now().isoformat(timespec="seconds")
        mine["updated_by"] = info["name"]
        _save_json(SETTINGS_FILE, settings)
    # The watchlist is private to the team, so the log says only that it changed.
    parts = [f"{k}={v}" for k, v in (body.levels or {}).items()]
    parts += [f"ping {k}={v}" for k, v in (body.members or {}).items()]
    parts += ["watchlist"] if slugs is not None else []
    parts += [f"quiet={body.quiet}"] if body.quiet is not None else []
    log_write(info, f"changed {team} notifications: {', '.join(parts) or 'nothing'}")
    return _view(team)


@router.post("/api/fo-notifications/{team}/test")
def send_test(team: str, body: TestBody, info: dict = Depends(get_token_info)):
    team = _team_for(info, team)
    if body.event not in EVENTS:
        raise HTTPException(status_code=422, detail=f"Unknown notification '{body.event}'")
    channel = fo_channels.channel_id(team)
    if not active() or not channel:
        raise HTTPException(status_code=409, detail=fo_channels.status(team).get("problem") or "The thread hasn't been made yet.")
    if fo_channels.held(team):
        raise HTTPException(status_code=409, detail="Someone who left the front office is still in the thread. Nothing posts until the bot has removed them.")
    if not discord_transport.send_now(channel, render(team, EVENTS[body.event]["example"](team), test=True),
                                      max_burst=MAX_BURST, burst_window=BURST_WINDOW):
        raise HTTPException(status_code=502, detail="Discord refused the message.")
    log_write(info, f"sent a test {body.event} notification to {team}")
    return {"ok": True}


@router.post("/api/fo-notifications/{team}/thread")
def sync_thread(team: str, info: dict = Depends(get_token_info)):
    """Add everyone in the front office again, making the thread if it's gone."""
    team = _team_for(info, team)
    if not active():
        raise HTTPException(status_code=503, detail="Discord isn't set up on this server.")
    fo_channels.sync(team, again=True)
    if not fo_channels.channel_id(team):       # it had been deleted: this makes the new one
        fo_channels.sync(team, again=True)
    log_write(info, f"re-added {team}'s front office to its notifications thread")
    return _view(team)
