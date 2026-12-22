"""One private Discord thread per front office, under one shared channel.

The bot makes each thread in `#fo-notifications` and decides who is in it: the
members who hold that team's role and have linked their Discord. A thread shows
only to the people in it, plus server admins and anyone with Manage Threads.

- **Members follow the site.** `sync()` compares the team's role holders with
  who was added, and only calls Discord when they differ, so it is cheap to run
  often. Someone who leaves a thread on their own isn't added back until
  someone uses the settings page's button.
- **Someone who should be out blocks the thread.** If Discord won't remove a
  former front office member, `held()` is true and nothing posts until it does.
- **Only what the bot added is tracked** (`members`). Threads are made with
  `invitable` off, so nobody else can bring people in.

A private thread's creator can remove its members, so the bot doesn't need
Manage Threads. Thread ids are kept in `fo-channels.json`; losing that file
means a second set of threads.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Optional

import httpx

from . import discord_transport
from .auth import load_members
from .constants import DATA_DIR, TEAM_NAMES, VALID_TEAMS, logger
from .storage import _load_json, _save_json

CHANNELS_FILE = DATA_DIR / "fo-channels.json"
API = "https://discord.com/api/v10"
# #fo-notifications. Set the variable to nothing to turn the whole feature off.
PARENT = os.environ.get("DISCORD_FO_CHANNEL", "1584977554987548672").strip()
# Until launch, only these members get a thread, and only their teams get posts.
# To launch, make this empty: every front office is added within a minute.
TRIAL: tuple[str, ...] = ("bryn",)
PRIVATE_THREAD = 12
ARCHIVE_MINUTES = 10080        # a week, Discord's longest. A new post reopens it.
RETRY_SECONDS = 300
UNKNOWN_CHANNEL = 10003        # Discord's error code for a deleted thread

_lock = threading.RLock()
_retry_at: dict[str, float] = {}


class DiscordError(Exception):
    def __init__(self, status: int, code: int = 0):
        super().__init__(f"HTTP {status}, code {code}" if status else "no answer")
        self.status, self.code = status, code


def thread_name(team: str) -> str:
    return f"{TEAM_NAMES[team].split()[-1]} front office"


def wanted(team: str, members: Optional[dict] = None) -> set[str]:
    """Discord ids that belong in this team's thread. Literal role holders:
    admins hold every permission but aren't in every front office."""
    members = load_members() if members is None else members
    return {str(m["discord_id"]) for name, m in members.items()
            if (not TRIAL or name in TRIAL) and m.get("discord_id") and team.lower() in (m.get("roles") or [])}


# ── Reading the stored threads ────────────────────────────────────────────────

def load() -> dict:
    return _load_json(CHANNELS_FILE, {})


def _entry(team: str, data: Optional[dict] = None) -> dict:
    got = ((load() if data is None else data).get("teams") or {}).get(team) or {}
    return got if got.get("parent", PARENT) == PARENT else {}


def channel_id(team: str, data: Optional[dict] = None) -> Optional[str]:
    """The thread to post in, or None while there is nobody in it to read."""
    got = _entry(team, data)
    return got.get("id") if got.get("members") else None


def held(team: str, data: Optional[dict] = None) -> bool:
    """True while someone who left the front office is still in the thread."""
    return bool(set(_entry(team, data).get("members") or []) - wanted(team))


def in_thread(team: str) -> set[str]:
    return set(_entry(team).get("members") or [])


def status(team: str) -> dict:
    got = _entry(team)
    connected = bool(got.get("id") and got.get("members"))
    problem = got.get("problem")
    if not connected and not problem:
        problem = ("The thread hasn't been made yet." if wanted(team)
                   else "This is still being tested and hasn't opened to your team yet." if TRIAL
                   else "Nobody in this front office has linked their Discord. Run /link in the server first.")
    url = f"https://discord.com/channels/{got['guild']}/{got['id']}" if connected and got.get("guild") else None
    return {"connected": connected, "name": got.get("name"), "url": url, "problem": problem}


# ── Discord ───────────────────────────────────────────────────────────────────

def _call(method: str, path: str, body: Optional[dict] = None) -> dict:
    """One request. Waits out a rate limit; raises DiscordError otherwise."""
    for _ in range(4):
        try:
            r = httpx.request(method, f"{API}{path}", json=body, timeout=15,
                              headers={"Authorization": f"Bot {discord_transport.DISCORD_BOT_TOKEN}"})
        except httpx.HTTPError as exc:
            raise DiscordError(0) from exc
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {}
        if r.status_code == 429:
            time.sleep(min(float(data.get("retry_after") or 1), 30) + 0.25)
            continue
        if r.status_code >= 300:
            raise DiscordError(r.status_code, data.get("code") or 0)
        return data
    raise DiscordError(429)


def _intro(team: str) -> dict:
    return {"embeds": [{
        "title": f"{TEAM_NAMES[team]} front office",
        "url": f"https://nbn.today/teams/notifications/?team={team}",
        "color": 0x5865F2,
        "description": (
            f"The NBN bot posts here when something needs the {TEAM_NAMES[team].split()[-1]}: trades waiting on you, "
            "deadlines, replies to your offers.\n\n"
            "The bot adds everyone who holds the team's role on nbn.today and has linked their Discord. It removes "
            "them when they leave the front office. Server admins and moderators may be able to see this thread too.\n\n"
            f"[Choose what gets posted](https://nbn.today/teams/notifications/?team={team})")}],
        "allowed_mentions": {"parse": []}}


# ── Keeping them in step ──────────────────────────────────────────────────────

def _save(team: str, entry: Optional[dict]) -> None:
    data = load()
    teams = data.setdefault("teams", {})
    if entry is None:
        teams.pop(team, None)
    else:
        teams[team] = entry
    _save_json(CHANNELS_FILE, data)


def _sync_team(team: str, want: set[str], again: bool) -> None:
    entry = dict(_entry(team))
    made = not entry.get("id")
    if made:
        t = _call("POST", f"/channels/{PARENT}/threads", {
            "name": thread_name(team), "type": PRIVATE_THREAD, "invitable": False,
            "auto_archive_duration": ARCHIVE_MINUTES})
        entry = {"id": t["id"], "guild": t.get("guild_id"), "parent": PARENT, "name": t["name"], "members": []}
        _save(team, entry)      # before anything else can fail, or the next try makes a second one
    else:
        # People can't be added to or removed from a thread that has gone quiet.
        _call("PATCH", f"/channels/{entry['id']}", {"archived": False})
    have, refused = set(entry["members"]), set() if again else set(entry.get("refused") or [])
    path = f"/channels/{entry['id']}/thread-members"
    stuck = None
    try:
        for uid in sorted(have - want):
            try:
                _call("DELETE", f"{path}/{uid}")
            except DiscordError as exc:
                if exc.code == UNKNOWN_CHANNEL:
                    raise
                if exc.status != 404:       # 404: they had already left
                    stuck = exc
                    continue
            have.discard(uid)
        for uid in sorted(want if again else want - have - refused):
            try:
                _call("PUT", f"{path}/{uid}")
                have.add(uid)
                refused.discard(uid)
            except DiscordError as exc:
                if exc.code == UNKNOWN_CHANNEL or exc.status in (0, 429) or exc.status >= 500:
                    raise
                # Not in the server, most likely. Trying every minute won't help.
                refused.add(uid)
                have.discard(uid)
                logger.warning("fo_channels: could not add a member to %s's thread: %s", team, exc)
    finally:
        entry.update(members=sorted(have), refused=sorted(refused & want))
        entry.pop("problem", None)
        _save(team, entry)
    if made and have:
        discord_transport.send_now(entry["id"], _intro(team), max_burst=30, burst_window=900)
    if stuck:
        raise stuck


def sync(team: Optional[str] = None, *, again: bool = False) -> None:
    """Make missing threads and add or remove people. `again` re-adds everyone,
    including people who left the thread or couldn't be added before."""
    if not (PARENT and discord_transport.DISCORD_BOT_TOKEN):
        return
    with _lock:
        members = load_members()
        for t in [team] if team else sorted(VALID_TEAMS):
            entry, want = _entry(t), wanted(t, members)
            have = set(entry.get("members") or [])
            missing = want - have - set(entry.get("refused") or [])
            if not again and (not (missing or have - want) or time.time() < _retry_at.get(t, 0)):
                continue
            if not entry.get("id") and not want:
                continue
            try:
                _sync_team(t, want, again)
                _retry_at.pop(t, None)
            except DiscordError as exc:
                logger.warning("fo_channels: %s: %s", t, exc)
                _retry_at[t] = time.time() + RETRY_SECONDS
                if exc.code == UNKNOWN_CHANNEL and entry.get("id"):
                    _save(t, None)          # someone deleted it: make a new one
                    _retry_at.pop(t, None)
                    continue
                why = ("The bot isn't allowed to do that in the notifications channel. A server manager needs to check "
                       "its permissions." if exc.status == 403 else "Discord didn't answer. The bot will try again.")
                _save(t, {**_entry(t), "problem": why})


def recheck(team: str) -> None:
    """After a refused post: forget the thread if it has been deleted."""
    with _lock:
        entry = _entry(team)
        try:
            if entry.get("id"):
                _call("GET", f"/channels/{entry['id']}")
        except DiscordError as exc:
            if exc.code == UNKNOWN_CHANNEL:
                _save(team, None)
                _retry_at.pop(team, None)
