"""The live tradeblock board: one short message, posted daily and kept current.

One message in `DISCORD_TRADEBLOCK_CHANNEL`, made to fit a phone screen or two:
the best players being shopped, the best being listened on, what changed lately
and who is buying or selling. Two dropdowns (`PREFIX`) answer with any team's
whole block, shown only to whoever asked. A new board goes up each morning
(`POST_AT`, ET), which is what marks the channel unread, and the old one is
deleted once the new one is up, so there is only ever one.

Between posts the board is edited in place. Nothing reports changes to it: once
a minute it is rebuilt from the same files the site reads and compared with what
was last sent, so a desk save, a trade, a release and a new rating all show up
without any of those paths knowing the board exists. An unchanged board calls
Discord not at all.

Rules that must hold:

- **Off-limits assets never appear.** Only `players` and `picks` are listings.
- **A pick shows only while its team has a stake in it.** A trade takes the
  picks it moves off the block (`players.drop_dealt_picks`), but a draft or a
  correction to the pick ledger doesn't, so a used pick can still be listed in
  `trading-block.json`.
- **It stays short.** `TOP` names a list and `PER_TEAM` from any one team, or
  the two teams shopping half their roster would be all anyone sees. Detail
  belongs behind the dropdown, not in the message.
- **A player nobody has vouched for in two weeks isn't in the top lists**
  (`_unconfirmed`), or the same stale star heads the board every day. The
  dropdown still shows him.
- **No ids, no post.** Message ids are saved before anything relies on them, and
  the state file is written before the first post, so a disk that can't be
  written to doesn't get a new board every minute.

`tradeblock-board.json`: `{channel, date, messages: {board: {id, hash}}, stale:
[ids still to delete], emojis: {team: tag}, emoji_date}`. Losing it leaves the current board up, no
longer updated, beside a new one: delete the old one by hand.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import season_clock

from . import discord_transport as transport
from .constants import DATA_DIR, TEAM_NAMES, VALID_TEAMS, logger
from .league_time import league_now
from .playoff_odds import EAST
from .storage import _load_json, _parse_dollar, _save_json, read_csv

DISCORD_TRADEBLOCK_CHANNEL = os.environ.get("DISCORD_TRADEBLOCK_CHANNEL", "").strip()
BOARD_FILE = DATA_DIR / "tradeblock-board.json"
SITE = "https://nbn.today"

POST_AT = 11 * 60        # minutes past midnight ET
TICK_SECONDS = 60
RETRY_SECONDS = 15 * 60  # after Discord refuses something
UNKNOWN_MESSAGE = 10008

CONFERENCES = {"East": sorted(EAST), "West": sorted(VALID_TEAMS - EAST)}
COLOR = 0x1D428A

PREFIX = "tradeblock"   # custom_id: tradeblock:{East or West}, the value is the team
TOP = 5                 # names in each list
PER_TEAM = 2            # of them from any one team
RECENT_TEAMS = 4        # teams under Latest changes
RECENT_DAYS = 7         # and how far back that looks
NAME_MAX = 40
CARD_MAX = 4000         # Discord: 4,096 in one description

DIRECTION = {"buying": "Buying", "retooling": "Retooling", "selling": "Selling"}
SALARY = {"take_on": "can take on salary", "shed": "shedding salary"}
ASSETS = {"picks": "picks", "young": "young players", "vets": "vets",
          "expiring": "expiring deals", "cap_relief": "cap relief"}
# A note ending on one of these stopped mid-sentence.
UNFINISHED = {"a", "an", "the", "and", "or", "but", "to", "be", "of", "with", "is", "are", "if", "has", "than"}


# ── What the board says ───────────────────────────────────────────────────────

def _clip(text, limit: int) -> str:
    """A GM's note on one line, with markdown that would break the layout off."""
    text = " ".join(str(text or "").split())
    for ch in "\\*_`~|[]":
        text = text.replace(ch, "")
    if not limit or not text:
        return ""
    if len(text) > limit:
        cut = text[:limit - 1]
        # At a word, unless that would throw most of it away.
        return (cut.rsplit(" ", 1)[0] if " " in cut[limit // 2:] else cut).rstrip(" ,;:-") + "…"
    # Saved unfinished ("Has to be"): say so, or it reads as the board's mistake.
    return text + "…" if text.rsplit(" ", 1)[-1].lower() in UNFINISHED else text


def _dollars(n: int) -> str:
    """"$50M", "$4.8M", "$850K": whole millions from $10M up."""
    if n < 1_000_000:
        return f"${n / 1e3:.0f}K"
    return f"${n / 1e6:.1f}M" if n < 9_950_000 else f"${n / 1e6:.0f}M"


def _roster_index(team: str, bios: dict) -> dict[str, str]:
    """The block stores display names; this finds the slug behind each."""
    from .players import _block_key, _display_name
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    _, rows = read_csv(path) if path.exists() else ([], [])
    slugs = [(r.get("SLUG") or "").strip() for r in rows]
    return {_block_key(_display_name(bios[s].get("name", ""))): s for s in slugs if s in bios}


def _player_facts(slug: Optional[str], bios: dict, ovrs: dict, season: str) -> tuple[int, list[str]]:
    """(OVR for sorting, ["SG 84", "$12M"]). An unknown fact is left out."""
    from .players import _primary_pos
    bio = bios.get(slug) or {}
    history = ovrs.get(slug) or []
    ovr = history[-1]["ovr"] if history else 0
    salary = _parse_dollar((bio.get("salaries") or {}).get(season))
    facts = [" ".join(str(x) for x in (_primary_pos(slug, {}, bio) if bio else None, ovr) if x)]
    if bio.get("type") in ("two-way", "draft-rights"):
        facts.append(bio["type"].replace("-", " " if bio["type"] == "draft-rights" else "-"))
    elif salary:
        facts.append(_dollars(salary))
    return ovr, [f for f in facts if f]


def _changed(entry: Optional[dict]) -> str:
    """When a listing or a team's stance last changed. Entries from before
    `changed_at` have only a date, which sorts before any time that day."""
    e = entry or {}
    return e.get("changed_at") or max(e.get("stance_at") or "", e.get("added_at") or "", e.get("updated_at") or "")


def _unconfirmed(entry: dict, today: date) -> bool:
    """Has his team left him there for over two weeks without a word? Listing
    him, changing his stance or note, and the nudge's Still available button
    (which sets `snoozed_until` SNOOZE_DAYS ahead) all count as a word. Players
    only: picks are never nudged, so nobody is asked to confirm one."""
    from .roster_picks import SNOOZE_DAYS

    def day(key: str) -> Optional[date]:
        try:
            return date.fromisoformat((entry.get(key) or "")[:10])
        except ValueError:
            return None
    until = day("snoozed_until")
    said = [d for d in (day("added_at"), day("stance_at"), day("changed_at"),
                        until and until - timedelta(days=SNOOZE_DAYS)) if d]
    return bool(said) and (today - max(said)).days > SNOOZE_DAYS


def _line(label: str, facts: list[str], entry: dict, note_max: int) -> str:
    fire = "🔥 " if entry.get("stance") == "shopping" else ""
    note = _clip(entry.get("notes"), note_max)
    return f"{fire}{' · '.join([label, *facts])}" + (f"\n\u3000*{note}*" if note else "")


def _motive(motive: Optional[dict], note_max: int) -> tuple[str, str]:
    """("Buying · wants PG, vets", the team's note)."""
    m = motive or {}
    positions = m.get("wants_positions") or []
    wants = [*(["any position"] if len(positions) == 5 else positions), *(ASSETS.get(a, a) for a in m.get("wants_assets") or [])]
    bits = [DIRECTION.get(m.get("direction")), SALARY.get(m.get("salary")),
            f"wants {', '.join(wants)}" if wants else None]
    return " · ".join(b for b in bits if b), _clip(m.get("note"), note_max)


def _items(team: str, block: dict, bios: dict, ovrs: dict, season: str) -> list[dict]:
    """A team's listings, best player first, then picks by year:
    {name, facts, ovr, entry, known}. `known` is a player found on the roster."""
    from .players import _block_key, _display_name
    from .roster_picks import _pick_orig
    index = _roster_index(team, bios) if block["players"] else {}
    out = []
    for e in block["players"]:
        slug = index.get(_block_key(e.get("player")))
        ovr, facts = _player_facts(slug, bios, ovrs, season)
        # The bio's spelling: a block can hold an old one ("Cj Mccollum").
        name = _display_name(bios[slug]["name"]) if slug else _clip(e.get("player"), NAME_MAX)
        out.append({"name": name, "facts": facts, "ovr": ovr, "entry": e, "known": bool(slug)})
    out.sort(key=lambda i: (-i["ovr"], i["name"]))
    for p in sorted(block["picks"], key=lambda p: (p["year"], str(p["round"]), _pick_orig(team, p.get("team")))):
        orig = _pick_orig(team, p.get("team"))
        out.append({"name": f"{p['year']} {p['round']}" + (f" ({orig})" if orig != team else ""),
                    "facts": [], "ovr": 0, "entry": p, "known": False})
    return out


def _held(team: str, raw, claims: dict) -> dict:
    """A stored block, without the picks the team has no stake in."""
    from .roster_picks import _normalize_team_block
    block = _normalize_team_block(raw or [])
    return {**block, "picks": [p for p in block["picks"] if _holds(team, p, claims)]}


def _top(items: dict[str, list[dict]], stance: str, logos: dict) -> list[str]:
    """The best players league-wide with this stance, `PER_TEAM` a team at most.
    One his team has said nothing about in two weeks is left to its card."""
    today = league_now().date()
    ranked = sorted(((-i["ovr"], i["name"], t, i) for t, its in items.items() for i in its
                     if i["known"] and not _unconfirmed(i["entry"], today) and (i["entry"].get("stance") == "shopping") == (stance == "shopping")),
                    key=lambda r: r[:3])
    lines, used = [], Counter()
    for _, name, team, i in ranked:
        if len(lines) < TOP and used[team] < PER_TEAM:
            used[team] += 1
            logo = f"{logos[team]} " if team in logos else ""
            lines.append(logo + " · ".join([f"**{name}**", *i["facts"][:1], team]))
    return lines


def _last_names(items: list[dict]) -> str:
    """"Bane, Kuzma +11". Picks keep their whole name."""
    def short(i: dict) -> str:
        words = i["name"].split()
        if not i["known"] or len(words) < 2:
            return i["name"]
        return " ".join(words[-2:] if words[-1] in ("Jr.", "Sr.", "II", "III", "IV") else words[-1:])
    more = len(items) - 2
    return ", ".join(short(i) for i in items[:2]) + (f" +{more}" if more > 0 else "")


def _latest(blocks: dict[str, dict], items: dict[str, list[dict]], today: date) -> list[str]:
    """What the last few teams to change something did, newest first. A new
    listing is named ahead of an edit to an old one."""
    since = (today - timedelta(days=RECENT_DAYS)).isoformat()
    when = {t: max(map(_changed, [*(i["entry"] for i in items[t]), b.get("motive")])) for t, b in blocks.items()}
    lines = []
    for t in sorted(when, key=lambda t: when[t], reverse=True)[:RECENT_TEAMS]:      # ties stay alphabetical
        if when[t][:10] < since:
            break
        new = [i for i in items[t] if (i["entry"].get("added_at") or "") >= since]
        edited = [i for i in items[t] if _changed(i["entry"])[:10] >= since]
        lines.append(f"**{t}:** " + (f"listed {_last_names(new)}" if new else
                                     f"updated {_last_names(edited)}" if edited else "updated what they want"))
    return lines


_claims_cache: tuple = (None, {})


def _pick_claims() -> dict[tuple, set[str]]:
    """{(year, round, orig): teams with any stake} for picks not yet used.
    Resolving every pick is the one slow part of the board, so it is redone
    only when a file behind it changes."""
    global _claims_cache
    from picks_conveyance import registry, seed_store
    from .constants import PICKS_FILE
    from .roster_picks import _all_picks_flat, _pick_matches_team
    key = tuple(p.stat().st_mtime_ns if p.exists() else 0
                for p in (PICKS_FILE, registry.REGISTRY_FILE, seed_store.DEFAULT_OUT))
    if _claims_cache[0] != key:
        out = {}
        for p in _all_picks_flat():
            if p.get("player"):
                continue
            teams = {t for t in VALID_TEAMS if _pick_matches_team(p, t)}
            teams |= {leaf.get("team") for leaf in p.get("leaves") or []}
            teams.add((p.get("ladder") or {}).get("from"))
            out[(int(p["year"]), int(p["round"]), p["orig"])] = teams - {None}
        _claims_cache = (key, out)
    return _claims_cache[1]


def _holds(team: str, pick: dict, claims: dict) -> bool:
    from .roster_picks import _pick_orig
    return team in claims.get((int(pick["year"]), int(str(pick["round"])[0]), _pick_orig(team, pick.get("team"))), ())


def _emoji(tag: Optional[str]) -> dict:
    m = re.fullmatch(r"<(a?):(\w+):(\d+)>", tag or "")
    return {"emoji": {"id": m[3], "name": m[2], "animated": bool(m[1])}} if m else {}


def _picker(conf: str, blocks: dict[str, dict], logos: dict) -> dict:
    """A conference's dropdown. Two, because Discord allows 25 choices in one."""
    options = []
    for t in sorted(CONFERENCES[conf], key=TEAM_NAMES.get):
        b = blocks[t]
        n = len(b["players"]) + len(b["picks"])
        says = [f"{n} listed" if n else "Nothing listed", DIRECTION.get((b["motive"] or {}).get("direction"))]
        options.append({"label": TEAM_NAMES[t], "value": t, "description": " · ".join(s for s in says if s),
                        **_emoji(logos.get(t))})
    return {"type": 1, "components": [{"type": 3, "custom_id": f"{PREFIX}:{conf}", "options": options,
                                       "placeholder": f"See a team's block: {conf}"}]}


def render(blocks: dict, bios: dict, ovrs: dict, season: str, claims: dict, logos: Optional[dict] = None) -> dict:
    """The message."""
    logos = logos or {}
    held = {t: _held(t, blocks.get(t), claims) for t in sorted(VALID_TEAMS)}
    items = {t: _items(t, b, bios, ovrs, season) for t, b in held.items()}
    sections = [("🔥 Being shopped", _top(items, "shopping", logos)),
                ("👂 Biggest names listening", _top(items, "listening", logos)),
                ("🆕 Latest changes", _latest(held, items, league_now().date()))]
    parts = ["\n".join([f"**{head}**", *lines]) for head, lines in sections if lines]
    going = [(label, [t for t, b in held.items() if (b["motive"] or {}).get("direction") == way])
             for way, label in DIRECTION.items()]
    if any(teams for _, teams in going):
        parts.append("\n".join(f"**{label}:** {', '.join(teams)}" for label, teams in going if teams))
    return {
        "embeds": [{"title": "Tradeblock", "url": f"{SITE}/trade/#market", "color": COLOR,
                    "description": "\n\n".join(parts) or "Nothing listed.",
                    "footer": {"text": "Pick a team for its whole block"}}],
        "allowed_mentions": {"parse": []},
        "components": [*(_picker(c, held, logos) for c in CONFERENCES), {"type": 1, "components": [
            {"type": 2, "style": 5, "label": "Update my block", "url": f"{SITE}/trade/#desk"},
            {"type": 2, "style": 5, "label": "Full market", "url": f"{SITE}/trade/#market"}]}]}


def _data() -> tuple:
    from .players import ovr_shared, player_bios_shared
    from .roster_picks import load_trading_block
    return load_trading_block(), player_bios_shared(), ovr_shared(), season_clock.current_season(), _pick_claims()


def board(logos: Optional[dict] = None) -> dict[str, dict]:
    return {"board": render(*_data(), logos)}


# ── One team's block, for the dropdowns and /team block ───────────────────────

def team_card(team: str) -> dict:
    """The embed: where the team stands, then everything it has listed."""
    from .discord_league import _color
    blocks, bios, ovrs, season, claims = _data()
    block = _held(team, blocks.get(team), claims)
    items = _items(team, block, bios, ovrs, season)
    for note_max in (200, 100, 50, 0):      # the first that fits
        stand, note = _motive(block["motive"], note_max)
        lines = [_line(f"**{i['name']}**", i["facts"], i["entry"], note_max) for i in items] or ["Nothing listed."]
        text = "\n".join([*([stand] if stand else []), *([f"*{note}*"] if note else []),
                          *([""] if stand or note else []), *lines])
        if len(text) <= CARD_MAX:
            break
    if len(text) > CARD_MAX:
        text = text[:CARD_MAX].rsplit("\n", 1)[0] + "\n…"
    return {"title": f"{TEAM_NAMES[team]} — trading block", "url": f"{SITE}/trade/#market", "color": _color(team),
            "description": text, **({"footer": {"text": "🔥 actively shopping"}} if "🔥" in text else {})}


def handle_component(payload: dict) -> dict:
    """A team picked from a dropdown. Only whoever picked it sees the answer."""
    team = str(((payload.get("data") or {}).get("values") or [""])[0])
    data = {"embeds": [team_card(team)]} if team in VALID_TEAMS else {"content": "I don't know that team."}
    return {"type": 4, "data": {**data, "flags": 64, "allowed_mentions": {"parse": []}}}


# ── Team logos ────────────────────────────────────────────────────────────────

def match_emojis(emojis: list[dict]) -> dict[str, str]:
    """{team: "<:name:id>"} from the server's own emojis. Only a name that is
    the team's and nothing else counts ("lakers", "LAL", "lakers_logo"), since
    "lakers_cry" is somebody's joke. A throwback ("lakerstb") is second choice."""
    import import_trade_votes as iv
    best: dict[str, tuple] = {}
    for e in emojis:
        plain = iv._squash(e.get("name") or "")
        plain = plain.removesuffix("logo") or plain
        team = iv.EMOJI_NAMES.get(plain)
        if not team or not e.get("id") or e.get("available") is False:
            continue
        rank = (plain.endswith("tb"), bool(e.get("animated")), plain, str(e["id"]))
        if team not in best or rank < best[team][0]:
            best[team] = (rank, f"<{'a' if e.get('animated') else ''}:{e['name']}:{e['id']}>")
    return {t: tag for t, (_, tag) in sorted(best.items())}


_emoji_try = 0.0


def _emojis(state: dict, today: str) -> dict[str, str]:
    """The logos, looked up on the server once a day and kept in the state
    file. A failed lookup keeps the last ones: the board never waits on it."""
    global _emoji_try
    if state.get("emoji_date") != today and time.time() - _emoji_try >= RETRY_SECONDS:
        _emoji_try = time.time()
        try:
            guild = _call("GET", f"/channels/{DISCORD_TRADEBLOCK_CHANNEL}")["guild_id"]
            found = match_emojis(_call("GET", f"/guilds/{guild}/emojis"))
            state.update(emojis=found, emoji_date=today)
            _save_json(BOARD_FILE, state)
            missing = sorted(VALID_TEAMS - set(found))
            if missing:
                logger.info("tradeblock board: no server emoji named for %s", ", ".join(missing))
        except Exception as exc:
            logger.warning("tradeblock board: couldn't read the server's emojis: %s", exc)
    return state.get("emojis") or {}


def saved_logos() -> dict[str, str]:
    """{team: "<:name:id>"} as the board last saw them, without asking Discord."""
    return _load_json(BOARD_FILE, {}).get("emojis") or {}


# ── Keeping Discord in step ───────────────────────────────────────────────────

def _hash(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def _stamped(body: dict) -> dict:
    """With "as of" on the last embed. Left out of the hash, or every minute
    would be a change."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {**body, "embeds": [*body["embeds"][:-1], {**body["embeds"][-1], "timestamp": now}]}


def _call(method: str, path: str, body: Optional[dict] = None) -> dict:
    from .fo_channels import _call as call
    return call(method, path, body)


def _delete(channel: str, message_id: str) -> None:
    from .fo_channels import DiscordError
    try:
        _call("DELETE", f"/channels/{channel}/messages/{message_id}")
    except DiscordError as exc:
        if exc.status not in (403, 404):    # gone, or a channel the bot has lost: nothing to do
            raise


def _clear_stale(state: dict) -> None:
    for item in list(state.get("stale") or []):
        _delete(item["channel"], item["id"])
        state["stale"].remove(item)
        _save_json(BOARD_FILE, state)


def _post_new(state: dict, bodies: dict, today: str) -> None:
    """The new one up first, then the old comes down. The old may be two: until
    2026-12-30 the board was an East message and a West one."""
    channel = DISCORD_TRADEBLOCK_CHANNEL
    stale = state.setdefault("stale", [])
    _save_json(BOARD_FILE, state)       # can't record the ids, don't post
    fresh = {}
    for conf, body in bodies.items():
        mid = str(_call("POST", f"/channels/{channel}/messages", _stamped(body))["id"])
        fresh[conf] = {"id": mid, "hash": _hash(body)}
        stale.append({"channel": channel, "id": mid})
        _save_json(BOARD_FILE, state)
    up = {m["id"] for m in fresh.values()}
    old = [{"channel": state["channel"], "id": m["id"]} for m in (state.get("messages") or {}).values()]
    state.update(channel=channel, date=today, messages=fresh,
                 stale=[s for s in stale if s["id"] not in up] + old)
    _save_json(BOARD_FILE, state)


def tick() -> None:
    """Post today's board if it's due, otherwise edit whatever changed."""
    from .fo_channels import DiscordError
    now = league_now()
    today = now.date().isoformat()
    state = _load_json(BOARD_FILE, {})
    _clear_stale(state)
    bodies = board(_emojis(state, today))
    messages = state.get("messages") or {}
    missing = state.get("channel") != DISCORD_TRADEBLOCK_CHANNEL or set(messages) != set(bodies)
    open_ = now.hour * 60 + now.minute >= POST_AT
    if missing and not open_:
        return      # the first board, or one for a new channel, waits for the hour too
    if missing or (open_ and state.get("date") != today):
        _post_new(state, bodies, today)
        _clear_stale(state)
        return
    for conf, body in bodies.items():
        if messages[conf]["hash"] == _hash(body):
            continue
        try:
            _call("PATCH", f"/channels/{state['channel']}/messages/{messages[conf]['id']}", _stamped(body))
        except DiscordError as exc:
            if exc.code != UNKNOWN_MESSAGE:
                raise
            # Someone deleted it.
            _post_new(state, bodies, state["date"])
            _clear_stale(state)
            return
        messages[conf]["hash"] = _hash(body)
        _save_json(BOARD_FILE, state)


def _run() -> None:
    from . import tradeblock_alerts, tradeblock_howto
    while True:
        wait = TICK_SECONDS
        try:
            tick()
        except Exception as exc:      # the thread dying would freeze the board
            wait = RETRY_SECONDS
            logger.warning("tradeblock board: %s; trying again in %d min", exc, wait // 60)
        tradeblock_howto.step()
        tradeblock_alerts.step()
        time.sleep(wait)


_started = False


def start_tradeblock_board() -> None:
    """Called once, from the lifespan. Does nothing without a channel and token."""
    global _started
    if _started or not transport.configured(DISCORD_TRADEBLOCK_CHANNEL):
        return
    _started = True
    threading.Thread(target=_run, daemon=True, name="tradeblock-board").start()
