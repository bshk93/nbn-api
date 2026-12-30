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
- **One post in `REPEAT` and `PER_SEASON` a season** for one player on one
  team, so taking him off and listing him again can't be used to bump him.
  Going from listening to shopped counts too: inside `REPEAT` it only edits
  the post that is up.
- **Taken off and put back within `COMEBACK`, his post comes back** for what
  was left of its 24 hours and counts as the same one, so a slip costs
  nothing. Once a post: more would be a way to bump him.
- **Off-limits players never appear**, and nobody is pinged.

`tradeblock-alerts.json`: `{seen: {"OKC:embiid-joel": stance}, waiting: {key:
{at, kind}}, posted: {key: {at, season, times, kind, off, back}}, posts: [{id, channel, team, keys,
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
PER_SEASON = 3
COMEBACK = timedelta(hours=12)
FRESH = timedelta(hours=24)
TITLES = {"new": " is on the block", "shopped": " is being shopped"}    # after his name
NAMES = 10              # cards Discord allows in one post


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
                out[f"{team}:{slug}"] = {**item, "slug": slug, "bio": bios[slug]}
    return out


def _stance(item: dict) -> str:
    return "shopping" if item["entry"].get("stance") == "shopping" else "listening"


def _fresh(item: dict, now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(item["entry"].get("changed_at") or "") < FRESH
    except (ValueError, TypeError):
        return False


def render(team: str, items: list[dict], kind: str, motive: dict | None) -> dict:
    """A card a player, in the #fa-news style, and one roster button."""
    from .discord_league import _color
    from .fa_notify import link_button, news_card
    plan, _ = board._motive(motive, 0)
    cards = []
    for item in items[:NAMES]:
        doing = "shopping him" if _stance(item) == "shopping" else "listening to offers"
        text = f"The {TEAM_NAMES[team]} are {doing}."
        note = board._clip(item["entry"].get("notes"), 200)
        if note:
            text += f"\n*{note}*"
        card = news_card(item["slug"], text, item["name"] + TITLES[kind], _color(team),
                         [("Their plan", plan)] if plan else None, bio=item["bio"])
        # The salary is the only money in `facts`, and a player can have none.
        pay = [f for f in item["facts"] if f.startswith("$")]
        foot = " · ".join(filter(None, [(card.get("footer") or {}).get("text"), *pay]))
        if foot:
            card["footer"] = {"text": foot}
        cards.append(card)
    more = len(items) - NAMES
    return {"content": f"+{more} more on their block" if more > 0 else "",
            "embeds": cards,
            "components": link_button(f"{TEAM_NAMES[team]} roster", f"{board.SITE}/teams/rosters/#{team.lower()}"),
            "allowed_mentions": {"parse": []}}


def _used_up(last: dict | None, season: str, now: datetime) -> bool:
    """Whether this team has had its posts for this player: one in `REPEAT`,
    `PER_SEASON` in a season. An entry from before the count was kept is one."""
    if not last:
        return False
    return (now - datetime.fromisoformat(last["at"]) < REPEAT
            or (last.get("season", season) == season and last.get("times", 1) >= PER_SEASON))


def _comes_back(last: dict | None, now: datetime) -> bool:
    """Whether a relisted player gets his own post back: it came down because
    he was taken off, under `COMEBACK` ago, and still had time to run."""
    return bool(last and last.get("off") and now - datetime.fromisoformat(last["off"]) < COMEBACK
                and now + 2 * WAIT < datetime.fromisoformat(last["at"]) + UP_FOR)


def _notice(state: dict, listed: dict[str, dict], season: str, now: datetime) -> None:
    """Put new big names in `waiting`, and forget the ones who came off."""
    seen, waiting, posted = state["seen"], state["waiting"], state["posted"]
    for key in [k for k in waiting if k not in listed]:
        del waiting[key]
    for key, item in listed.items():
        stance, before = _stance(item), seen.get(key)
        shopped = before == "listening" and stance == "shopping"
        if before is not None and not shopped:
            if key in waiting and waiting[key]["kind"] == "shopped" and stance == "listening":
                del waiting[key]        # changed his mind before it went out
            continue
        last = posted.get(key)
        if before is None and key not in waiting and _comes_back(last, now):
            up = next((p for p in state["posts"] if p["at"] == last["at"] and p["team"] == key[:3]), None)
            if up:                      # it's still there for his teammate
                up["keys"] = sorted({*up["keys"], key})
                del last["off"]
            elif not last.get("back"):  # once a post, or it could be bumped all day
                kind = last.get("kind", "new") if stance == "shopping" else "new"
                waiting[key] = {"at": now.isoformat(), "kind": kind, "back": last["at"]}
            continue
        if item["ovr"] < MIN_OVR or not _fresh(item, now) or key in waiting:
            continue
        if _used_up(last, season, now):
            continue
        waiting[key] = {"at": now.isoformat(), "kind": "shopped" if shopped else "new"}
    state["seen"] = {k: _stance(i) for k, i in listed.items()}


def _body(post: dict, listed: dict, blocks: dict) -> dict:
    from .roster_picks import _normalize_team_block
    items = sorted((listed[k] for k in post["keys"]), key=lambda i: (-i["ovr"], i["name"]))
    motive = _normalize_team_block(blocks.get(post["team"]) or [])["motive"]
    return render(post["team"], items, post["kind"], motive)


def _keep_up(state: dict, listed: dict, blocks: dict, now: datetime) -> None:
    """Take down what has had its day or lost its players, edit what changed."""
    from .fo_channels import DiscordError
    for post in list(state["posts"]):
        for k in [k for k in post["keys"] if k not in listed]:
            post["keys"].remove(k)
            if k in state["posted"]:
                state["posted"][k]["off"] = now.isoformat()
        if not post["keys"] or now - datetime.fromisoformat(post["at"]) >= UP_FOR:
            board._delete(post["channel"], post["id"])
            state["posts"].remove(post)
        else:
            body = _body(post, listed, blocks)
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


def _announce(state: dict, listed: dict, blocks: dict, season: str, now: datetime) -> None:
    waiting = state["waiting"]
    # A post coming back keeps its first clock, so it never mixes with new names.
    due = sorted({(k.split(":")[0], w.get("back", "")) for k, w in waiting.items()
                  if now - datetime.fromisoformat(w["at"]) >= WAIT})
    for team, back in due:
        mine = {k: w for k, w in waiting.items() if k.startswith(team + ":") and w.get("back", "") == back}
        kind = "shopped" if all(w["kind"] == "shopped" for w in mine.values()) else "new"
        post = {"channel": board.DISCORD_TRADEBLOCK_CHANNEL, "team": team, "keys": sorted(mine),
                "kind": kind, "at": back or now.isoformat()}
        body = _body(post, listed, blocks)
        # Marked as done before it is sent: a crash in between loses one
        # alert, where the other way round would repeat it every minute.
        before = {k: state["posted"].get(k) for k in mine}
        for k in mine:
            del waiting[k]
            was = before[k] or {}
            if back:
                state["posted"][k] = {**{f: v for f, v in was.items() if f != "off"}, "back": True}
                continue
            times = was.get("times", 1) if was and was.get("season", season) == season else 0
            state["posted"][k] = {"at": now.isoformat(), "season": season, "times": times + 1, "kind": kind}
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
    _notice(state, listed, data[3], now)
    if board._hash(state) != was:
        _save_json(ALERTS_FILE, state)
    _announce(state, listed, data[0], data[3], now)
    _keep_up(state, listed, data[0], now)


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
