"""A post of its own when a big name goes on the block, up for 24 hours.

The live board (`tradeblock_board.py`) changes by quiet edits, so nobody hears
about a star listed at 3pm. This posts one message in the same channel when a
player rated `MIN_OVR` or better is newly listed, or goes from listening to
being shopped, and deletes it `UP_FOR` later, or sooner if he comes off.

Like the board it polls: `step()` runs on the board's thread once a minute and
compares every block with what it last saw. Rules that must hold:

- **Turning it on is silent.** With no state file it only notes who is listed.
- **It waits `WAIT` first**, so a misclick undone at once isn't
  announced; a note typed later is edited in. Whoever else the team lists meanwhile goes in the same post.
- **Only a fresh change counts** (`changed_at` within `FRESH`). Otherwise a
  block or roster that failed to read for a minute would come back as a league
  full of new listings.
- **Not twice in `REPEAT`** for one player on one team, except that a player
  announced as listening can be announced once more as shopped. The new post
  then takes him off the old one.
- **Off-limits players never appear**, and nobody is pinged.

`tradeblock-alerts.json`: `{seen: {"OKC:embiid-joel": stance}, waiting: {key:
{at, kind}}, posted: {key: {at, stance}}, posts: [{id, channel, team, keys,
kind, at, hash}]}`. Losing it leaves any alert that is up to be deleted by hand.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from . import tradeblock_board as board
from .constants import DATA_DIR, TEAM_NAMES, VALID_TEAMS, logger
from .league_time import league_now
from .storage import _load_json, _save_json

ALERTS_FILE = DATA_DIR / "tradeblock-alerts.json"

MIN_OVR = 81
WAIT = timedelta(minutes=1)
UP_FOR = timedelta(hours=24)
REPEAT = timedelta(days=7)
FRESH = timedelta(hours=24)
TITLES = {"new": "🚨 New on the block", "shopped": "🔥 Now being shopped"}
NAMES = 10              # in one post; the daily board's dropdown has the rest


def _listed(data: tuple) -> dict[str, dict]:
    """{"OKC:embiid-joel": listing} for every player on a block and that team's roster."""
    from .players import _block_key
    blocks, bios, ovrs, season, claims = data
    out = {}
    for team in sorted(VALID_TEAMS):
        block = board._held(team, blocks.get(team), claims)
        index = board._roster_index(team, bios) if block["players"] else {}
        for item in board._items(team, {**block, "picks": []}, bios, ovrs, season):
            slug = index.get(_block_key(item["entry"].get("player")))
            if slug:
                out[f"{team}:{slug}"] = item
    return out


def _stance(item: dict) -> str:
    return "shopping" if item["entry"].get("stance") == "shopping" else "listening"


def _fresh(item: dict, now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(item["entry"].get("changed_at") or "") < FRESH
    except (ValueError, TypeError):
        return False


def render(team: str, items: list[dict], kind: str, motive: dict | None, logo: str = "") -> dict:
    from .discord_league import _color
    lines = [board._line(f"**{i['name']}**", [*i["facts"], _stance(i)], i["entry"], 200) for i in items[:NAMES]]
    if len(items) > NAMES:
        lines.append(f"+{len(items) - NAMES} more")
    stand, _ = board._motive(motive, 0)
    lines += ["", (f"{logo} " if logo else "") + " · ".join(s for s in (TEAM_NAMES[team], stand) if s)]
    return {
        "embeds": [{"title": TITLES[kind],
                    "url": f"{board.SITE}/trade/#market", "color": _color(team), "description": "\n".join(lines)}],
        "components": [{"type": 1, "components": [
            {"type": 2, "style": 5, "label": f"{TEAM_NAMES[team]} roster",
             "url": f"{board.SITE}/teams/rosters/#{team.lower()}"}]}],
        "allowed_mentions": {"parse": []}}


def _notice(state: dict, listed: dict[str, dict], now: datetime) -> None:
    """Put new big names in `waiting`, and forget the ones who came off."""
    seen, waiting, posted = state["seen"], state["waiting"], state["posted"]
    for key in [k for k in waiting if k not in listed]:
        del waiting[key]
    for key in [k for k, p in posted.items() if now - datetime.fromisoformat(p["at"]) >= REPEAT]:
        del posted[key]
    for key, item in listed.items():
        stance, before = _stance(item), seen.get(key)
        shopped = before == "listening" and stance == "shopping"
        if before is not None and not shopped:
            if key in waiting and waiting[key]["kind"] == "shopped" and stance == "listening":
                del waiting[key]        # changed his mind before it went out
            continue
        if item["ovr"] < MIN_OVR or not _fresh(item, now) or key in waiting:
            continue
        last = posted.get(key)
        if last and not (last["stance"] == "listening" and stance == "shopping"):
            continue
        waiting[key] = {"at": now.isoformat(), "kind": "shopped" if shopped else "new"}
    state["seen"] = {k: _stance(i) for k, i in listed.items()}


def _body(post: dict, listed: dict, blocks: dict, logos: dict) -> dict:
    from .roster_picks import _normalize_team_block
    items = sorted((listed[k] for k in post["keys"]), key=lambda i: (-i["ovr"], i["name"]))
    motive = _normalize_team_block(blocks.get(post["team"]) or [])["motive"]
    return render(post["team"], items, post["kind"], motive, logos.get(post["team"], ""))


def _keep_up(state: dict, listed: dict, blocks: dict, logos: dict, now: datetime) -> None:
    """Take down what has had its day or lost its players, edit what changed."""
    from .fo_channels import DiscordError
    for post in list(state["posts"]):
        post["keys"] = [k for k in post["keys"] if k in listed]
        if not post["keys"] or now - datetime.fromisoformat(post["at"]) >= UP_FOR:
            board._delete(post["channel"], post["id"])
            state["posts"].remove(post)
        else:
            body = _body(post, listed, blocks, logos)
            if board._hash(body) == post["hash"]:
                continue
            try:
                board._call("PATCH", f"/channels/{post['channel']}/messages/{post['id']}", body)
                post["hash"] = board._hash(body)
            except DiscordError as exc:
                if exc.code != board.UNKNOWN_MESSAGE:
                    raise
                state["posts"].remove(post)     # someone deleted it: leave it gone
        _save_json(ALERTS_FILE, state)


def _announce(state: dict, listed: dict, blocks: dict, logos: dict, now: datetime) -> None:
    waiting = state["waiting"]
    due = sorted({k.split(":")[0] for k, w in waiting.items() if now - datetime.fromisoformat(w["at"]) >= WAIT})
    for team in due:
        mine = {k: waiting[k] for k in list(waiting) if k.startswith(team + ":")}
        kind = "shopped" if all(w["kind"] == "shopped" for w in mine.values()) else "new"
        post = {"channel": board.DISCORD_TRADEBLOCK_CHANNEL, "team": team, "keys": sorted(mine),
                "kind": kind, "at": now.isoformat()}
        body = _body(post, listed, blocks, logos)
        # Marked as done before it is sent: a crash in between loses one
        # alert, where the other way round would repeat it every minute.
        before = {k: state["posted"].get(k) for k in mine}
        for k in mine:
            del waiting[k]
            state["posted"][k] = {"at": now.isoformat(), "stance": _stance(listed[k])}
        _save_json(ALERTS_FILE, state)
        try:
            post["id"] = str(board._call("POST", f"/channels/{post['channel']}/messages", body)["id"])
        except Exception:
            waiting.update(mine)
            for k, was in before.items():
                if was:
                    state["posted"][k] = was
                else:
                    del state["posted"][k]
            _save_json(ALERTS_FILE, state)
            raise
        post["hash"] = board._hash(body)
        for old in state["posts"]:      # the next pass edits or deletes these
            old["keys"] = [k for k in old["keys"] if k not in mine]
        state["posts"].append(post)
        _save_json(ALERTS_FILE, state)


def tick() -> None:
    now = league_now()
    data = board._data()
    listed = _listed(data)
    state = _load_json(ALERTS_FILE, None)
    if state is None:
        _save_json(ALERTS_FILE, {"seen": {k: _stance(i) for k, i in listed.items()},
                                 "waiting": {}, "posted": {}, "posts": []})
        return
    was = board._hash(state)
    _notice(state, listed, now)
    if board._hash(state) != was:
        _save_json(ALERTS_FILE, state)
    logos = board.saved_logos()
    _announce(state, listed, data[0], logos, now)
    _keep_up(state, listed, data[0], logos, now)


_next_try = 0.0


def step() -> None:
    """`tick`, with its failures kept from the board, whose thread this is."""
    global _next_try
    if time.time() < _next_try:
        return
    try:
        tick()
    except Exception as exc:
        _next_try = time.time() + board.RETRY_SECONDS
        logger.warning("tradeblock alerts: %s; trying again in %d min", exc, board.RETRY_SECONDS // 60)
