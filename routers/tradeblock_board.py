"""The live tradeblock board: every team's block, posted daily and kept current.

Two messages in `DISCORD_TRADEBLOCK_CHANNEL`, East then West, with a button to
the trade hub's desk. A new board goes up each morning (`POST_AT`, ET), which is
what marks the channel unread, and the old one is deleted once the new one is
up, so there is only ever one.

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
- **Two messages, always.** A third could only be added below whatever was said
  in the channel since. A board that outgrows Discord's limits drops notes, then
  shortens long lists with "+N more" (`TRIMS`).
- **A player nobody has vouched for in two weeks is folded into "+N more"**, but
  only while his team has more than `KEEP` things listed (`_unconfirmed`).
- **No ids, no post.** Message ids are saved before anything relies on them, and
  the state file is written before the first post, so a disk that can't be
  written to doesn't get a new board every minute.

`tradeblock-board.json`: `{channel, date, messages: {East: {id, hash}, West:
{…}}, stale: [ids still to delete], emojis: {team: tag},
emoji_date}`. Losing it leaves the current board up, no
longer updated, beside a new one: delete the old one by hand.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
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
COLORS = {"East": 0x1D428A, "West": 0xC8102E}

EMBED_MAX = 4000        # Discord: 4,096 in one description
MESSAGE_MAX = 5800      # Discord: 6,000 over a message's embeds
# (longest note, most assets per team), loosest first. The first that fits wins.
TRIMS = ((200, 99), (100, 99), (50, 99), (0, 99), (0, 12), (0, 8), (0, 5), (0, 3))

KEEP = 3                # a team always shows this many, however old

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
    """(OVR for sorting, ["SG", "84 OVR", "$12.3M"]). An unknown fact is left out."""
    from .players import _primary_pos
    bio = bios.get(slug) or {}
    history = ovrs.get(slug) or []
    ovr = history[-1]["ovr"] if history else 0
    salary = _parse_dollar((bio.get("salaries") or {}).get(season))
    facts = [_primary_pos(slug, {}, bio) if bio else None, f"{ovr} OVR" if ovr else None]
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


def _newest(block: dict) -> str:
    return max(map(_changed, [*block["players"], *block["picks"], block.get("motive")]))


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


def _team_section(team: str, block: dict, bios: dict, ovrs: dict, season: str,
                  note_max: int, most: int, logo: str = "") -> str:
    """One team's part of the board, or "" when it has said nothing."""
    from .players import _block_key, _display_name
    from .roster_picks import _pick_orig
    index = _roster_index(team, bios) if block["players"] else {}
    # Newest change first, then players by rating, then picks by year.
    items = []
    for e in block["players"]:
        slug = index.get(_block_key(e.get("player")))
        ovr, facts = _player_facts(slug, bios, ovrs, season)
        # The bio's spelling: a block can hold an old one ("Cj Mccollum").
        name = _display_name(bios[slug]["name"]) if slug else e.get("player") or ""
        items.append((_changed(e), (0, -ovr, name), _line(f"**{name}**", facts, e, note_max),
                      _unconfirmed(e, league_now().date())))
    for p in block["picks"]:
        orig = _pick_orig(team, p.get("team"))
        items.append((_changed(p), (1, p["year"], f"{p['round']} {orig}"),
                      _line(f"{p['year']} {p['round']}" + (f" ({orig})" if orig != team else ""), [], p, note_max), False))
    items.sort(key=lambda i: i[1])
    items.sort(key=lambda i: i[0], reverse=True)
    room = max(KEEP - sum(not i[3] for i in items), 0)      # for the newest of the old ones
    lines = []
    for _, _, line, old in items:
        if old and not room:
            continue
        room -= old
        lines.append(line)
    lines = lines[:most]
    if len(lines) < len(items):
        lines.append(f"+{len(items) - len(lines)} more")
    stand, note = _motive(block.get("motive"), note_max)
    if not lines and not stand and not note:
        return ""
    head = (f"{logo} " if logo else "") + f"__**{TEAM_NAMES[team]}**__" + (f" — {stand}" if stand else "")
    return "\n".join([head, *([f"\u3000*{note}*"] if note else []), *lines])


def _pack(sections: list[str]) -> list[str]:
    """Sections joined into as few descriptions as fit, never splitting a team."""
    out: list[str] = []
    for s in sections:
        if out and len(out[-1]) + 2 + len(s) <= EMBED_MAX:
            out[-1] += "\n\n" + s
        else:
            out.append(s)
    return out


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


def render(conf: str, blocks: dict, bios: dict, ovrs: dict, season: str, claims: dict,
           logos: Optional[dict] = None) -> dict:
    """One conference's message."""
    from .roster_picks import _normalize_team_block
    norm = {t: _normalize_team_block(blocks.get(t) or []) for t in CONFERENCES[conf]}
    for t, b in norm.items():
        b["picks"] = [p for p in b["picks"] if _holds(t, p, claims)]
    order = sorted(norm, key=lambda t: _newest(norm[t]), reverse=True)     # ties stay alphabetical
    # A team with a stance but no listings has its own section, so it isn't here.
    empty = [t for t, b in norm.items() if not b["players"] and not b["picks"] and not _motive(b["motive"], 1)[0]
             and not _clip((b["motive"] or {}).get("note"), 1)]
    tail = f"*Nothing listed: {', '.join(empty)}*" if empty else ""
    title = f"Tradeblock · {conf}"
    footer = "Newest changes first · 🔥 actively shopping"
    for note_max, most in TRIMS:
        sections = [s for t in order
                    if (s := _team_section(t, norm[t], bios, ovrs, season, note_max, most, (logos or {}).get(t, "")))]
        parts = _pack([*sections, *([tail] if tail else [])])
        if sum(map(len, parts)) + len(title) + len(footer) <= MESSAGE_MAX and all(len(p) <= EMBED_MAX for p in parts):
            break
    embeds = [{"description": p, "color": COLORS[conf]} for p in parts]
    embeds[0].update(title=title, url=f"{SITE}/trade/#market")
    embeds[-1]["footer"] = {"text": footer}
    body = {"embeds": embeds, "allowed_mentions": {"parse": []}}
    if conf == "West":      # the bottom of the board
        body["components"] = [{"type": 1, "components": [
            {"type": 2, "style": 5, "label": "Update my block", "url": f"{SITE}/trade/#desk"},
            {"type": 2, "style": 5, "label": "Full market", "url": f"{SITE}/trade/#market"}]}]
    return body


def board(logos: Optional[dict] = None) -> dict[str, dict]:
    from .players import ovr_shared, player_bios_shared
    from .roster_picks import load_trading_block
    blocks, bios, ovrs = load_trading_block(), player_bios_shared(), ovr_shared()
    season = season_clock.current_season()
    claims = _pick_claims()
    return {c: render(c, blocks, bios, ovrs, season, claims, logos) for c in CONFERENCES}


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
    """Both messages up first, then the old two come down. Until both are up
    the new ones count as stale, so a half-posted board is what gets removed."""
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
            # Someone deleted it. Put a whole board up, so East stays above West.
            _post_new(state, bodies, state["date"])
            _clear_stale(state)
            return
        messages[conf]["hash"] = _hash(body)
        _save_json(BOARD_FILE, state)


def _run() -> None:
    while True:
        wait = TICK_SECONDS
        try:
            tick()
        except Exception as exc:      # the thread dying would freeze the board
            wait = RETRY_SECONDS
            logger.warning("tradeblock board: %s; trying again in %d min", exc, wait // 60)
        time.sleep(wait)


_started = False


def start_tradeblock_board() -> None:
    """Called once, from the lifespan. Does nothing without a channel and token."""
    global _started
    if _started or not transport.configured(DISCORD_TRADEBLOCK_CHANNEL):
        return
    _started = True
    threading.Thread(target=_run, daemon=True, name="tradeblock-board").start()
