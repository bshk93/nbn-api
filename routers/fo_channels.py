"""Which Discord channel is each team's front office (`#spurs-fo`)?

The bot lists the server's channels and matches them by name. Two rules matter
more than convenience:

- **A channel everyone can see is refused**, even with the right name. These
  messages name offers, holds and trade talks the rest of the league isn't
  meant to read.
- **A channel we can't check is refused**, for the same reason.

The map is kept in `fo-channels.json` and looked up again every few hours. If
Discord can't be reached the old map stays. An admin can set an id by hand
(`manual`), which goes through the same checks.
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Optional

import httpx

from . import discord_transport
from .constants import DATA_DIR, TEAM_NAMES, VALID_TEAMS, logger
from .league_time import league_now
from .storage import _load_json, _save_json

CHANNELS_FILE = DATA_DIR / "fo-channels.json"
API = "https://discord.com/api/v10"
REFRESH_SECONDS = 6 * 3600
RETRY_SECONDS = 900

ADMINISTRATOR = 0x8
VIEW_CHANNEL = 0x400
SEND_MESSAGES = 0x800
EMBED_LINKS = 0x4000
NEEDED = ((VIEW_CHANNEL, "View Channel"), (SEND_MESSAGES, "Send Messages"), (EMBED_LINKS, "Embed Links"))

_EXTRA = {
    "PHI": ["76ers", "sixers"], "POR": ["blazers", "trailblazers"], "MIN": ["wolves", "timberwolves"],
    "CLE": ["cavs"], "DAL": ["mavs"], "GSW": ["dubs", "gs"], "NYK": ["ny"], "NOP": ["pels", "no"],
    "SAS": ["sa"], "OKC": ["thunder"], "PHX": ["pho"], "WAS": ["wiz"], "MEM": ["grizz"], "BKN": ["brk"],
}

_lock = threading.RLock()
_next_refresh = 0.0


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def aliases(team: str) -> set[str]:
    full = TEAM_NAMES[team]
    return {_norm(x) for x in [team, full, full.split()[-1], *_EXTRA.get(team, [])]}


def team_of(channel_name: str) -> Optional[str]:
    """'#spurs-fo' → 'SAS'. None when it isn't a front office channel's name."""
    name = _norm(channel_name)
    for team in VALID_TEAMS:
        if any(name == a + tail for a in aliases(team) for tail in ("fo", "frontoffice")):
            return team
    return None


# ── Reading the stored map ────────────────────────────────────────────────────

def load() -> dict:
    return _load_json(CHANNELS_FILE, {})


def channel_id(team: str, data: Optional[dict] = None) -> Optional[str]:
    return ((load() if data is None else data).get("teams") or {}).get(team, {}).get("id")


def status(team: str) -> dict:
    data = load()
    got = (data.get("teams") or {}).get(team) or {}
    problem = None
    if not got.get("id"):
        problem = (data.get("problems") or {}).get(team) or (
            f"The bot can't find a channel named like #{_norm(TEAM_NAMES[team].split()[-1])}-fo."
            if data.get("checked_at") else "The channels haven't been looked up yet.")
    return {"connected": bool(got.get("id")), "name": got.get("name"), "manual": bool(got.get("manual")),
            "problem": problem}


def overview() -> dict:
    data = load()
    return {"checked_at": data.get("checked_at"), "error": data.get("error")}


# ── Permissions ───────────────────────────────────────────────────────────────

def effective(guild_id: str, roles: dict[str, int], channel: dict, member_roles: list[str],
              member_id: str = "") -> int:
    """Discord's own order: @everyone, then roles, then the channel's overwrites
    for @everyone, for roles together, and for the member."""
    perms = roles.get(guild_id, 0)
    for r in member_roles:
        perms |= roles.get(r, 0)
    if perms & ADMINISTRATOR:
        return ~0
    over = {o["id"]: (int(o.get("allow") or 0), int(o.get("deny") or 0))
            for o in channel.get("permission_overwrites") or []}
    allow, deny = over.get(guild_id, (0, 0))
    perms = perms & ~deny | allow
    allow = deny = 0
    for r in member_roles:
        a, d = over.get(r, (0, 0))
        allow, deny = allow | a, deny | d
    perms = perms & ~deny | allow
    allow, deny = over.get(member_id, (0, 0))
    return perms & ~deny | allow


def check(guild: dict, channel: dict) -> Optional[str]:
    """Why this channel can't be used, or None when it can."""
    name = channel.get("name")
    if channel.get("type") not in (0, 5):
        return f"#{name} isn't a text channel."
    if effective(guild["id"], guild["roles"], channel, []) & VIEW_CHANNEL:
        return f"Everyone in the server can see #{name}, so nothing is posted there. Make it private first."
    mine = effective(guild["id"], guild["roles"], channel, guild["my_roles"], guild["me"])
    lacks = [label for bit, label in NEEDED if not mine & bit]
    if lacks:
        return f"The bot needs {', '.join(lacks)} in #{name}. A server manager can turn that on."
    return None


# ── Looking them up ───────────────────────────────────────────────────────────

def _get(path: str):
    r = httpx.get(f"{API}{path}", timeout=15,
                  headers={"Authorization": f"Bot {discord_transport.DISCORD_BOT_TOKEN}"})
    r.raise_for_status()
    return r.json()


def _guilds() -> list[dict]:
    me = _get("/users/@me")["id"]
    fixed = os.environ.get("DISCORD_GUILD_ID", "")
    ids = [fixed] if fixed else [g["id"] for g in _get("/users/@me/guilds")]
    return [{"id": gid, "me": me,
             "roles": {r["id"]: int(r["permissions"]) for r in _get(f"/guilds/{gid}/roles")},
             "my_roles": _get(f"/guilds/{gid}/members/{me}").get("roles") or [],
             "channels": _get(f"/guilds/{gid}/channels")} for gid in ids]


def match(guilds: list[dict], old: dict) -> tuple[dict, dict]:
    """(teams, problems) from a fresh look at the server."""
    teams, problems = {}, {}
    by_id = {c["id"]: (g, c) for g in guilds for c in g["channels"]}
    named: dict[str, list] = {}
    for g, c in by_id.values():
        team = team_of(c.get("name", "")) if c.get("type") in (0, 5) else None
        if team:
            named.setdefault(team, []).append((g, c))
    for team in VALID_TEAMS:
        prev = (old.get("teams") or {}).get(team) or {}
        if prev.get("manual"):
            manual_id = prev.get("manual_id") or prev.get("id")
            found = [by_id[manual_id]] if manual_id in by_id else []
            keep = {"manual": True, "manual_id": manual_id}
            if not found:
                teams[team] = keep
                problems[team] = "The channel an admin picked is gone, or the bot can't see it."
                continue
        else:
            found, keep = named.get(team, []), {}
        if len(found) > 1:
            problems[team] = "More than one channel matches: " + ", ".join(f"#{c['name']}" for _, c in found) + "."
        elif found:
            g, c = found[0]
            why = check(g, c)
            if why:
                problems[team] = why
            else:
                keep = {**keep, "id": c["id"], "name": c["name"]}
        if keep:
            teams[team] = keep
    return teams, problems


def refresh() -> bool:
    global _next_refresh
    with _lock:
        old = load()
        try:
            teams, problems = match(_guilds(), old)
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            logger.warning("fo_channels: lookup failed: %s", f"HTTP {code}" if code else type(exc).__name__)
            _save_json(CHANNELS_FILE, {**old, "error": "Discord didn't answer the last channel lookup."})
            _next_refresh = time.time() + RETRY_SECONDS
            return False
        _save_json(CHANNELS_FILE, {"checked_at": league_now().isoformat(timespec="seconds"), "error": None,
                                   "teams": teams, "problems": problems})
        _next_refresh = time.time() + REFRESH_SECONDS
        return True


def refresh_if_due() -> None:
    if time.time() >= _next_refresh:
        refresh()


def set_manual(team: str, new_id: Optional[str]) -> Optional[str]:
    """Point a team at a channel id, or back to the name match with None.
    Returns the problem when it can't be used, having changed nothing."""
    with _lock:
        before = load()
        teams = dict(before.get("teams") or {})
        teams.pop(team, None)
        if new_id:
            teams[team] = {"manual": True, "manual_id": new_id}
        _save_json(CHANNELS_FILE, {**before, "teams": teams})
        if not refresh():
            _save_json(CHANNELS_FILE, before)
            return "Discord didn't answer, so nothing changed. Try again in a minute."
        after = load()
        if new_id and not channel_id(team, after):
            _save_json(CHANNELS_FILE, before)
            return (after.get("problems") or {}).get(team) or "That channel can't be used."
        return None
