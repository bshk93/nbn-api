"""Discord interactions (slash commands).

Discord delivers slash commands as HTTPS POSTs to a single Interactions Endpoint
URL (configured in the Discord Developer Portal). Every request is signed with
the application's Ed25519 key and MUST be verified, or Discord refuses to even
register the endpoint. This router exposes that one endpoint and dispatches by
command name.

Commands are stateless reads against the static stats CSVs the R build produces
in the nbn-today repo, so responses are returned inline (type 4) well within
Discord's 3-second deadline. No bot gateway / long-running process is involved.

Setup (one-time, see register_discord_commands.py and docs):
  * DISCORD_PUBLIC_KEY env var — the app's public key (hex), used to verify sigs.
  * Register the command definitions once via register_discord_commands.py.
  * Point the portal's "Interactions Endpoint URL" at /api/discord/interactions.
"""

import colorsys
import csv
import io
import json
import logging
import os
import re
from difflib import get_close_matches
from pathlib import Path

from fastapi import APIRouter, Request, Response

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from .constants import TEAM_NAMES, DERIVED_DIR, DATA_DIR, ATTRIBUTES_FILE, PLAYER_BIOS_FILE, OVR_FILE  # NBS_DATA_DIR; holds raw playoff box scores
from .storage import _load_json, _current_league_year, _parse_dollar
from .auth import _members_lock, load_members, save_members
from .tips import perform_tip, TipError
from .invest import compute_member_pnl  # per-stock P&L
from .players import _display_name  # 'LAST, FIRST' bio name -> title-case 'First Last'
from .players import player_bios_shared, ovr_shared
from season_clock import season_starting
from .constants import SITE_DIR as _SITE_DIR

logger = logging.getLogger("nbn-api.discord")

router = APIRouter()

DISCORD_PUBLIC_KEY = os.environ.get("DISCORD_PUBLIC_KEY", "")
# Discord user id allowed to /link accounts (bootstraps the admin before anyone
# is linked). Members with the `admin` role can also link once they're linked.
DISCORD_ADMIN_ID = os.environ.get("DISCORD_ADMIN_ID", "")

# Stats CSVs live in the site repo (written by build/build.sh), not in DATA_DIR.
SITE_DIR = _SITE_DIR  # constants.SITE_DIR
SEASONS_CSV  = DERIVED_DIR / "players" / "player_seasons.csv"
PLAYOFFS_CSV = DERIVED_DIR / "players" / "player_seasons_playoffs.csv"
AWARDS_CSV   = DERIVED_DIR / "players" / "player_awards.csv"
STANDINGS_CSV = DERIVED_DIR / "standings" / "standings-history.csv"
BRACKETS_CSV  = DERIVED_DIR / "standings" / "playoff-brackets.csv"
H2H_CSV       = DERIVED_DIR / "data" / "h2h-alltime.csv"
H2H_PO_CSV    = DERIVED_DIR / "data" / "h2h-playoffs.csv"
BALANCES_JSON = DATA_DIR / "member-balances.json"
ALLSTATS_GLOB = "allstats-*.csv"

# Stat option value -> (CSV column, display label) for /leaders.
LEADER_STATS = {
    "PTS": "Points", "REB": "Rebounds", "AST": "Assists",
    "STL": "Steals", "BLK": "Blocks", "3PM": "3-Pointers",
}

ROUND_NAMES = {"1": "First Round", "2": "Conf Semifinals",
               "3": "Conf Finals", "4": "NBN Finals"}

# Discord interaction + response type enums (from the Discord API docs).
PING                       = 1
APPLICATION_COMMAND        = 2
PONG                       = 1
MESSAGE_COMPONENT          = 3   # a button click
CHANNEL_MESSAGE            = 4   # CHANNEL_MESSAGE_WITH_SOURCE
EPHEMERAL                  = 1 << 6  # message flag: only the invoker sees it

# Fields summed when collapsing multiple team-rows into one season, mirroring
# aggregateBySeasonRows() in players/index.html.
SUM_FIELDS = ["G", "MIN", "PTS", "REB", "AST", "STL", "BLK", "TOV", "PF",
              "FGM", "FGA", "3PM", "3PA", "FTM", "FTA", "GMSC"]

NBN_BLUE = 0x1D63E6  # fallback embed accent
GREEN    = 0x2ECC71
RED      = 0xE74C3C


# Team primary colors — used as the embed accent for the player's current team.
TEAM_COLORS = {
    "ATL": 0xE03A3E, "BKN": 0x000000, "BOS": 0x007A33, "CHA": 0x1D1160,
    "CHI": 0xCE1141, "CLE": 0x860038, "DAL": 0x00538C, "DEN": 0x0E2240,
    "DET": 0xC8102E, "GSW": 0x1D428A, "HOU": 0xCE1141, "IND": 0xFDBB30,
    "LAC": 0xC8102E, "LAL": 0x552583, "MEM": 0x5D76A9, "MIA": 0x98002E,
    "MIL": 0x00471B, "MIN": 0x0C2340, "NOP": 0x0C2340, "NYK": 0xF58426,
    "OKC": 0x007AC1, "ORL": 0x0077C0, "PHI": 0x006BB6, "PHX": 0x1D1160,
    "POR": 0xE03A3E, "SAC": 0x5A2D81, "SAS": 0xC4CED4, "TOR": 0xCE1141,
    "UTA": 0x002B5C, "WAS": 0x002B5C,
}


# ── Signature verification ────────────────────────────────────────────────────

def _verify(request_body: bytes, signature: str, timestamp: str) -> bool:
    if not DISCORD_PUBLIC_KEY or not signature or not timestamp:
        return False
    try:
        vk = VerifyKey(bytes.fromhex(DISCORD_PUBLIC_KEY))
        vk.verify(timestamp.encode() + request_body, bytes.fromhex(signature))
        return True
    except (BadSignatureError, ValueError):
        return False


# ── Stats CSV loading (mtime-cached) ──────────────────────────────────────────

_csv_cache: dict[str, tuple[float, list[dict]]] = {}


def _load_csv(path: Path) -> list[dict]:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    cached = _csv_cache.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]
    rows = list(csv.DictReader(io.StringIO(path.read_text())))
    _csv_cache[str(path)] = (mtime, rows)
    return rows


# ── Player name resolution ────────────────────────────────────────────────────

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _display(player_field: str) -> str:
    """'Durant, Kevin' -> 'Kevin Durant'."""
    if "," in player_field:
        last, _, first = player_field.partition(",")
        return f"{first.strip()} {last.strip()}"
    return player_field


def resolve_player(query: str, players: dict[str, str] | None = None, usage: str = "/player stats player:<name>"):
    """Resolve a free-form name to (slug, display_name), or return a dict of
    suggestions / not-found info. By default, only players who actually have
    stats rows are considered (those are the only ones /stats et al. can show);
    pass a different slug->display_name universe (e.g. attribute data) to
    resolve against that instead."""
    if players is None:
        rows = _load_csv(SEASONS_CSV)
        # slug -> display name (one entry per player)
        players = {}
        for r in rows:
            slug = (r.get("SLUG") or "").strip()
            if slug and slug not in players:
                players[slug] = _display(r.get("PLAYER", ""))

    q = _norm(query)
    if not q:
        return {"error": f"Usage: `{usage}`"}

    # Index normalized name + slug -> slug.
    by_name: dict[str, str] = {}
    for slug, name in players.items():
        by_name.setdefault(_norm(name), slug)
        by_name.setdefault(_norm(slug), slug)

    # 1) exact normalized match
    if q in by_name:
        slug = by_name[q]
        return slug, players[slug]

    # 2) substring match
    contains = [(slug, name) for slug, name in players.items() if q in _norm(name)]
    if len(contains) == 1:
        return contains[0]
    if len(contains) > 1:
        names = sorted({name for _, name in contains})[:8]
        return {"error": f"**{query}** is ambiguous. Did you mean: "
                         + ", ".join(names) + "?"}

    # 3) fuzzy fallback
    close = get_close_matches(q, list(by_name.keys()), n=5, cutoff=0.6)
    if close:
        names = sorted({players[by_name[c]] for c in close})
        return {"error": f"No exact match for **{query}**. Did you mean: "
                         + ", ".join(names) + "?"}
    return {"error": f"No player found matching **{query}**."}


# ── Season aggregation ────────────────────────────────────────────────────────

def _to_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def aggregate_seasons(rows: list[dict]) -> list[dict]:
    """Collapse a player's rows into one entry per season. When a player has
    >1 team in a season (mid-season trade), the teams are listed chronologically
    (by LAST_DATE) joined with '->', and the stats are summed."""
    by_season: dict[str, dict] = {}
    for r in rows:
        season = r.get("SEASON", "")
        if not season or season == "NA":
            continue
        agg = by_season.setdefault(season, {"SEASON": season, "_teams": []})
        agg["_teams"].append((r.get("LAST_DATE", ""), r.get("TEAM", "")))
        for f in SUM_FIELDS:
            agg[f] = agg.get(f, 0.0) + _to_num(r.get(f))

    out = []
    for agg in by_season.values():
        teams = [t for _, t in sorted(agg["_teams"], key=lambda x: x[0])]
        # de-dupe while preserving chronological order
        seen, ordered = set(), []
        for t in teams:
            if t and t not in seen:
                seen.add(t)
                ordered.append(t)
        agg["TEAM"] = "/".join(ordered) if ordered else "—"
        out.append(agg)
    out.sort(key=lambda a: _season_sort_key(a["SEASON"]))
    return out


def _season_sort_key(season: str) -> float:
    m = re.match(r"(\d+)", season)
    return float(m.group(1)) if m else 0.0


# ── /stats response formatting ────────────────────────────────────────────────

def _pg(agg, field, d=1):
    g = agg.get("G", 0.0)
    return f"{agg.get(field, 0.0) / g:.{d}f}" if g else "0.0"


def _pct(agg, made, att):
    a = agg.get(att, 0.0)
    return f"{agg.get(made, 0.0) / a * 100:.1f}" if a else "—"


# columns: (header, min-width, left-aligned?, value-fn)
_COLS = [
    ("SEASON", 6, True,  lambda a: a["SEASON"].replace(" Playoffs", "")),
    ("TEAM",   4, True,  lambda a: a["TEAM"]),
    ("G",      2, False, lambda a: str(int(a.get("G", 0)))),
    ("MPG",    4, False, lambda a: _pg(a, "MIN")),
    ("PPG",    4, False, lambda a: _pg(a, "PTS")),
    ("RPG",    4, False, lambda a: _pg(a, "REB")),
    ("APG",    4, False, lambda a: _pg(a, "AST")),
    ("SPG",    4, False, lambda a: _pg(a, "STL")),
    ("BPG",    4, False, lambda a: _pg(a, "BLK")),
]


def _table(seasons: list[dict]) -> str:
    # Size each column to the widest cell (incl. header), then join with a space
    # so values never collide even when one fills its column exactly.
    cells = [[fn(a) for _, _, _, fn in _COLS] for a in seasons]
    widths = []
    for i, (h, w, _, _) in enumerate(_COLS):
        widths.append(max([w, len(h)] + [len(row[i]) for row in cells]))

    def fmt(values):
        return " ".join(
            v.ljust(widths[i]) if _COLS[i][2] else v.rjust(widths[i])
            for i, v in enumerate(values)
        )

    lines = [fmt([h for h, _, _, _ in _COLS])]
    lines += [fmt(row) for row in cells]
    return "\n".join(lines)


def _grid(cols: list[tuple[str, bool]], rows: list[list[str]]) -> str:
    """Generic auto-width table. `cols` is [(header, left_aligned?), …]; `rows`
    is a list of equal-length string lists. Columns are space-separated so cells
    never collide."""
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, (h, _) in enumerate(cols)]

    def fmt(vals):
        return " ".join(v.ljust(widths[i]) if cols[i][1] else v.rjust(widths[i])
                        for i, v in enumerate(vals))

    return "\n".join([fmt([h for h, _ in cols])] + [fmt(r) for r in rows])


def _short_name(player: str) -> str:
    """'Green, Jalen' -> 'J. Green'."""
    p = player.strip()
    if "," in p:
        last, _, first = p.partition(",")
        first, last = first.strip(), last.strip().title()
        return (f"{first[0].upper()}. {last}" if first else last)
    return p


def _player_meta(rows: list[dict]) -> tuple[str, str]:
    """Photo URL + most-recent team from a player's raw rows (latest LAST_DATE)."""
    photo, team = "", ""
    latest = ""
    for r in rows:
        d = r.get("LAST_DATE", "")
        if d >= latest:
            latest = d
            team = (r.get("TEAM") or "").strip()
        if not photo and (r.get("PHOTO_URL") or "").strip():
            photo = r["PHOTO_URL"].strip()
    return photo, team


def _error(msg: str) -> dict:
    return {"type": CHANNEL_MESSAGE, "data": {"content": msg, "flags": EPHEMERAL}}


def _player_embed(slug: str, name: str, meta_rows: list[dict],
                  description: str, footer: str) -> dict:
    """Standard player card shared by all player commands: name links to the
    profile, accent colored to the current team, photo on its own line below."""
    photo, team = _player_meta(meta_rows)
    if len(description) > 4090:  # embed description hard cap is 4096
        description = description[:4080] + "\n…"
    embed = {
        "title": name,
        "url": f"https://nbn.today/players/?p={slug}",
        "color": TEAM_COLORS.get(team, NBN_BLUE),
        "description": description,
        "footer": {"text": footer + (f" · {team}" if team else "")},
    }
    if photo:
        # `image` (full-width, own line, below the text) rather than `thumbnail`
        # (top-right) so the photo never narrows the stat tables.
        embed["image"] = {"url": photo}
    return {"type": CHANNEL_MESSAGE, "data": {"embeds": [embed]}}


def stats_response(query: str) -> dict:
    resolved = resolve_player(query)
    if isinstance(resolved, dict):  # error / suggestions
        return _error(resolved["error"])
    slug, name = resolved

    reg_rows = [r for r in _load_csv(SEASONS_CSV)  if (r.get("SLUG") or "").strip() == slug]
    po_rows  = [r for r in _load_csv(PLAYOFFS_CSV) if (r.get("SLUG") or "").strip() == slug]
    reg = aggregate_seasons(reg_rows)
    po  = aggregate_seasons(po_rows)

    if not reg and not po:
        return _error(f"No stats on record for **{name}**.")

    sections = []
    if reg:
        sections.append("**Regular Season**\n```\n" + _table(reg) + "\n```")
    if po:
        sections.append("**Playoffs**\n```\n" + _table(po) + "\n```")
    return _player_embed(slug, name, reg_rows or po_rows,
                         "\n".join(sections), "NBN season averages")


# ── /career ───────────────────────────────────────────────────────────────────

def _sum_rows(rows: list[dict]) -> dict:
    agg = {f: 0.0 for f in SUM_FIELDS}
    for r in rows:
        for f in SUM_FIELDS:
            agg[f] += _to_num(r.get(f))
    return agg


def _career_block(label: str, rows: list[dict]) -> str:
    if not rows:
        return ""
    a = _sum_rows(rows)
    g = int(a["G"]) or 1
    avg = (f"{a['PTS']/g:.1f} PPG · {a['REB']/g:.1f} RPG · {a['AST']/g:.1f} APG"
           f" · {a['STL']/g:.1f} SPG · {a['BLK']/g:.1f} BPG")
    shoot = f"{_pct(a,'FGM','FGA')} FG% · {_pct(a,'3PM','3PA')} 3P% · {_pct(a,'FTM','FTA')} FT%"
    totals = (f"{int(a['PTS']):,} PTS · {int(a['REB']):,} REB · {int(a['AST']):,} AST"
              f" · {int(a['3PM']):,} 3PM")
    return (f"**{label} — {int(a['G'])} G**\n"
            f"{avg}\n{shoot}\nTotals: {totals}")


def career_response(query: str) -> dict:
    resolved = resolve_player(query)
    if isinstance(resolved, dict):
        return _error(resolved["error"])
    slug, name = resolved

    reg_rows = [r for r in _load_csv(SEASONS_CSV)  if (r.get("SLUG") or "").strip() == slug]
    po_rows  = [r for r in _load_csv(PLAYOFFS_CSV) if (r.get("SLUG") or "").strip() == slug]
    if not reg_rows and not po_rows:
        return _error(f"No stats on record for **{name}**.")

    blocks = [b for b in (_career_block("Regular Season", reg_rows),
                          _career_block("Playoffs", po_rows)) if b]
    return _player_embed(slug, name, reg_rows or po_rows,
                         "\n\n".join(blocks), "NBN career")


# ── /ratings ──────────────────────────────────────────────────────────────────
# Backed by player-attributes.json (scraped from 2kratings.com by
# build/scrape_2k_attributes.py in the site repo), keyed by NBN slug ->
# a list of snapshots (append-only, current = last entry). Mirrors the
# category grouping used on the player profile page (players/index.html).

_ATTR_CATEGORIES = [
    ("Shooting", ["three_point_shot", "mid_range_shot", "close_shot", "free_throw", "shot_iq", "offensive_consistency"]),
    ("Finishing", ["layup", "driving_dunk", "standing_dunk", "post_hook", "post_fade", "post_control", "draw_foul", "hands"]),
    ("Athleticism", ["speed", "strength", "agility", "vertical", "hustle", "stamina", "overall_durability"]),
    ("Playmaking", ["ball_handle", "speed_with_ball", "pass_accuracy", "pass_vision", "pass_iq"]),
    ("Defense & Rebounding", ["block", "steal", "pass_perception", "interior_defense", "perimeter_defense",
                              "defensive_consistency", "help_defense_iq", "defensive_rebound", "offensive_rebound"]),
    ("Intangibles", ["intangibles"]),
]

_ATTR_LABELS = {
    "three_point_shot": "3PT Shot", "mid_range_shot": "Mid-Range", "close_shot": "Close Shot",
    "free_throw": "Free Throw", "shot_iq": "Shot IQ", "offensive_consistency": "Off. Consistency",
    "layup": "Layup", "driving_dunk": "Driving Dunk", "standing_dunk": "Standing Dunk",
    "post_hook": "Post Hook", "post_fade": "Post Fade", "post_control": "Post Control",
    "draw_foul": "Draw Foul", "hands": "Hands",
    "speed": "Speed", "strength": "Strength", "agility": "Agility", "vertical": "Vertical",
    "hustle": "Hustle", "stamina": "Stamina", "overall_durability": "Durability",
    "ball_handle": "Ball Handle", "speed_with_ball": "Speed w/ Ball", "pass_accuracy": "Pass Accuracy",
    "pass_vision": "Pass Vision", "pass_iq": "Pass IQ",
    "block": "Block", "steal": "Steal", "pass_perception": "Pass Perception",
    "interior_defense": "Interior Def.", "perimeter_defense": "Perimeter Def.",
    "defensive_consistency": "Def. Consistency", "help_defense_iq": "Help Def. IQ",
    "defensive_rebound": "Def. Rebound", "offensive_rebound": "Off. Rebound",
    "intangibles": "Intangibles",
}


def _kv_table(rows: list[tuple[str, str]]) -> str:
    label_w = max(len(lbl) for lbl, _ in rows)
    val_w = max(len(val) for _, val in rows)
    return "\n".join(f"{lbl.ljust(label_w)} {val.rjust(val_w)}" for lbl, val in rows)


def _ovr_color(ovr) -> int:
    try:
        n = int(ovr)
    except (TypeError, ValueError):
        return NBN_BLUE
    t = max(0.0, min(1.0, (n - 60) / 40))
    r, g, b = colorsys.hls_to_rgb(t * 120 / 360, 0.45, 0.55)
    return (int(r * 255) << 16) + (int(g * 255) << 8) + int(b * 255)


def ratings_response(query: str) -> dict:
    attrs_data = _load_json(ATTRIBUTES_FILE, {})
    bios = _load_json(PLAYER_BIOS_FILE, {})
    # player-bios.json stores names upper-cased ("ADEBAYO, BAM"), unlike the
    # stats CSVs other commands read (already properly cased) -- title-case
    # here to match, same as _display_name() in routers/players.py.
    players = {slug: _display(bios[slug]["name"]).title()
               for slug, entries in attrs_data.items() if entries and slug in bios}

    resolved = resolve_player(query, players=players, usage="/player ratings player:<name>")
    if isinstance(resolved, dict):
        return _error(resolved["error"])
    slug, name = resolved

    snap = attrs_data[slug][-1]
    attrs = snap.get("attributes", {})
    ovr = snap.get("2k_ovr")
    potential = attrs.get("potential")

    fields = []
    for label, keys in _ATTR_CATEGORIES:
        rows = [(_ATTR_LABELS.get(k, k), str(attrs[k])) for k in keys if k in attrs]
        if not rows:
            continue
        fields.append({"name": label, "value": f"```\n{_kv_table(rows)}\n```", "inline": True})

    header = f"**OVR {ovr}**" if ovr is not None else "**OVR —**"
    if potential:
        header += f"  ·  Potential **{potential}**"

    photo = (bios.get(slug, {}).get("photo_url") or "").strip()
    embed = {
        "title": name,
        "url": f"https://nbn.today/players/?p={slug}",
        "color": _ovr_color(ovr),
        "description": header,
        "fields": fields,
        "footer": {"text": f"2K attributes via 2kratings.com · as of {snap.get('date', '?')}"},
    }
    if photo:
        embed["image"] = {"url": photo}
    return {"type": CHANNEL_MESSAGE, "data": {"embeds": [embed]}}


# ── /team-ratings ────────────────────────────────────────────────────────────
# Mirrors the "Team Attributes" tab on /frivolities: each team's average 2K
# attributes across its top 8 rostered players by 2K overall, plus that team's
# rank (1 = best) among all 30 teams in each attribute.

def _team_top8(team: str, attrs_data: dict, bios: dict, current_season: str) -> list[dict]:
    """Top 8 rostered players by 2K overall for one team. The SLUG-only roster
    CSV lists every roster-adjacent entry, which includes non-players like
    "draft-rights" (stashed/undrafted draft rights -- a cap hold, not an
    active roster spot) and "" (unsigned, no salary). Bio type alone isn't
    enough either: a player whose contract has expired into a UFA/RFA cap
    hold keeps type == "player" until re-signed or renounced (§3.10), so also
    require an actual salary figure for the current season -- a hold with no
    real contract has none.
    """
    roster_path = DATA_DIR / f"{team.lower()}-roster.csv"
    players = []
    for r in _load_csv(roster_path):
        slug = (r.get("SLUG") or "").strip()
        if not slug:
            continue
        bio = bios.get(slug, {})
        if bio.get("type") not in ("player", "two-way"):
            continue
        if not bio.get("salaries", {}).get(current_season):
            continue
        entries = attrs_data.get(slug)
        if not entries:
            continue
        snap = entries[-1]
        ovr = snap.get("2k_ovr")
        if not isinstance(ovr, int):
            continue
        players.append({"slug": slug, "ovr": ovr, "attrs": snap.get("attributes", {})})
    players.sort(key=lambda p: -p["ovr"])
    return players[:8]


def _league_attr_table(attrs_data: dict, bios: dict, current_season: str) -> dict[str, dict]:
    """{team: {'ovr': avg, attr_key: avg, ...}} built the same way for every
    team, so columns are comparable for ranking."""
    keys = [k for _, ks in _ATTR_CATEGORIES for k in ks]
    out = {}
    for team in TEAM_NAMES:
        top8 = _team_top8(team, attrs_data, bios, current_season)
        if not top8:
            continue
        row = {"ovr": sum(p["ovr"] for p in top8) / len(top8)}
        for k in keys:
            vals = [p["attrs"][k] for p in top8 if k in p["attrs"]]
            row[k] = sum(vals) / len(vals) if vals else None
        out[team] = row
    return out


def _ranks_for(league: dict[str, dict], key: str) -> dict[str, int]:
    """Standard competition ranking (ties share a rank, e.g. 4, 4, 6) for one
    column across teams -- an 8-player average has denominator 8, so exact
    ties between teams are common and shouldn't be split apart arbitrarily."""
    ordered = sorted(
        ((team, row[key]) for team, row in league.items() if row.get(key) is not None),
        key=lambda tv: -tv[1],
    )
    ranks, rank = {}, 1
    for i, (team, v) in enumerate(ordered):
        if i > 0 and v != ordered[i - 1][1]:
            rank = i + 1
        ranks[team] = rank
    return ranks


def team_ratings_response(team_arg: str) -> dict:
    team = team_arg.strip().upper()
    if team not in TEAM_NAMES:
        return _error(f"Unknown team **{team_arg}**. Use a 3-letter abbreviation, e.g. `HOU`.")

    attrs_data = _load_json(ATTRIBUTES_FILE, {})
    bios = _load_json(PLAYER_BIOS_FILE, {})
    league = _league_attr_table(attrs_data, bios, _current_league_year())
    row = league.get(team)
    if not row:
        return _error(f"No 2K attribute data for **{TEAM_NAMES[team]}**'s roster yet.")

    n_teams = len(league)
    ovr_rank = _ranks_for(league, "ovr").get(team)

    fields = []
    for label, ks in _ATTR_CATEGORIES:
        rows = []
        for k in ks:
            v = row.get(k)
            if v is None:
                continue
            rank = _ranks_for(league, k).get(team)
            rows.append((_ATTR_LABELS.get(k, k), f"{v:.1f} (#{rank})"))
        if rows:
            fields.append({"name": label, "value": f"```\n{_kv_table(rows)}\n```", "inline": True})

    header = f"**2K OVR {row['ovr']:.1f}** (#{ovr_rank} of {n_teams})"

    embed = {
        "title": f"{TEAM_NAMES[team]} — Team Ratings",
        "url": "https://nbn.today/frivolities/",
        "color": TEAM_COLORS.get(team, NBN_BLUE),
        "description": header,
        "fields": fields,
        "footer": {"text": "2K attributes via 2kratings.com · average + league rank across top 8 rostered players by 2K overall"},
    }
    return {"type": CHANNEL_MESSAGE, "data": {"embeds": [embed]}}


# ── /roster ───────────────────────────────────────────────────────────────────
# Vertical depth chart: one block per position (PG→C), starter bolded on top,
# reserves below by OVR. The starting five is picked the same way as the team
# page's Rosters tab and /preview: the team's saved rotation (GET /api/rotations)
# when it has one -- _rotation_five, a port of rotationFive in teams/lineup.js --
# else the search below, a direct port of computeStartingFive there. Keep both
# in sync with the JS. Reserves are bucketed by primary position (pos[0]),
# not full eligibility.
#
# A player's CURRENT-season cap_holds entry (this season is itself a pending
# option / non-guaranteed year, or the player is only on the roster via an
# unrenounced UFA/RFA hold) is shown as a plain-text tag, not color -- Discord
# markdown bold and ANSI color can't apply to the same run of text (bold only
# renders outside a fenced code block; ANSI color only renders inside one),
# and the starter needing to be bold wins that trade-off. Tags reuse the
# site's PO/TO/NG shorthand from contract.js; UFA/RFA have no shorter form.

DEPTH_SLOTS = ["PG", "SG", "SF", "PF", "C"]

_HOLD_TAG = {"UFA": "UFA", "RFA": "RFA", "PLAYER_OPT": "PO", "TEAM_OPT": "TO", "NON_GTD": "NG"}


def _player_line(p: dict, bold: bool, salary: bool = False) -> str:
    tag = f" ({_HOLD_TAG[p['hold_type']]})" if p.get("hold_type") in _HOLD_TAG else ""
    text = f"{_display_name(p['name_raw'])} — {_fmt_ovr(p['ovr'])}"
    if salary and p.get("salary"):
        text += f" · ${p['salary'] / 1e6:.1f}M"
    text += tag
    return f"**{text}**" if bold else text


def _compute_starting_five(players: list[dict]) -> list[dict | None]:
    """Port of computeStartingFive in nbn-today/teams/lineup.js, which is the
    rule: most slots filled, then highest total OVR, then fewest steps off each
    player's primary position (`primary`, else the first of `pos_list`), then
    OVR slot by slot. tests/test_js_mirrors.py runs both on the same rosters.
    Until 2026-11-16 this compared slot by slot straight after the fill count,
    so Discord could start a different five from the team page."""
    def ovr_of(p):
        try:
            return float(p.get("ovr") or 0)
        except (TypeError, ValueError):
            return 0.0

    candidates = []
    for slot in DEPTH_SLOTS:
        elig = [p for p in players if slot in (p.get("pos_list") or [])]
        elig.sort(key=lambda p: -ovr_of(p))   # stable, like Array.sort
        candidates.append(elig[:len(DEPTH_SLOTS)])

    def off_pos(p, i):
        primary = p.get("primary") or ((p.get("pos_list") or [None])[0])
        return abs(DEPTH_SLOTS.index(primary) - i) if primary in DEPTH_SLOTS else 0

    def score_of(assign):
        return (sum(1 for p in assign if p is not None),
                sum(ovr_of(p) for p in assign if p is not None),
                -sum(off_pos(p, i) for i, p in enumerate(assign) if p is not None),
                *(ovr_of(p) if p is not None else -1 for p in assign))

    used: set[int] = set()
    cur: list[dict | None] = [None] * len(DEPTH_SLOTS)
    best, best_score = None, None

    def search(i):
        nonlocal best, best_score
        if i == len(DEPTH_SLOTS):
            score = score_of(cur)
            if best_score is None or score > best_score:
                best_score, best = score, list(cur)
            return
        for p in candidates[i]:
            pid = id(p)
            if pid in used:
                continue
            used.add(pid)
            cur[i] = p
            search(i + 1)
            used.discard(pid)
            cur[i] = None
        cur[i] = None  # leaving the slot empty is always a legal branch
        search(i + 1)

    search(0)
    return best or [None] * len(DEPTH_SLOTS)


def _rotation_five(players: list[dict], rotation: dict | None,
                   fillers: list[dict] = ()) -> list[dict | None] | None:
    """The team's own starting five from its saved rotation (`{slot: slug}`),
    or None when that names no starter among `players`. Port of rotationFive in
    teams/lineup.js: positions are not checked -- where a player starts is the
    team's call. A slot whose saved starter has left the roster goes to the best
    of `fillers` at that position, and stays None only when none is eligible."""
    if not rotation:
        return None
    by_slug = {p["slug"]: p for p in players}
    used: set[str] = set()
    five: list[dict | None] = []
    for slot in DEPTH_SLOTS:
        p = by_slug.get(rotation.get(slot))
        if p is None or p["slug"] in used:
            five.append(None)
            continue
        used.add(p["slug"])
        five.append(p)
    if not any(five):
        return None
    open_slots = [slot for slot, p in zip(DEPTH_SLOTS, five) if p is None]
    if not open_slots:
        return five
    fill = _compute_starting_five([
        {"ovr": p.get("ovr"), "player": p,
         "pos_list": [pos for pos in p.get("pos_list") or [] if pos in open_slots],
         "primary": p.get("primary") or ((p.get("pos_list") or [None])[0])}
        for p in fillers if p["slug"] not in used])
    return [p or (f["player"] if f else None) for p, f in zip(five, fill)]


def _team_rotation(team: str) -> dict | None:
    from .coaching_settings import get_rotations  # public order only, never minutes
    try:
        return get_rotations().get(team)
    except Exception:
        logger.exception("could not read rotations")
        return None


def _starting_five(team: str, players: list[dict]) -> tuple[list[dict | None], bool]:
    """(five, from_rotation) -- the saved rotation first, as /preview and the
    team page do (standard and two-way contracts are both eligible there), else
    the computed five over standard contracts only."""
    pool = [p for p in players if p["type"] in ("player", "two-way")]
    standard = [p for p in players if p["type"] == "player"]
    five = _rotation_five(pool, _team_rotation(team), standard)
    if five is not None:
        return five, True
    return _compute_starting_five(standard), False


def _roster_augmented(team: str, bios: dict | None = None, ovr_history: dict | None = None) -> list[dict]:
    """The roster, joined to bios and current OVR. Read-only, so by default it
    reads the shared parses (`player_bios_shared` / `ovr_shared`); a caller
    holding them already passes them in."""
    roster_path = DATA_DIR / f"{team.lower()}-roster.csv"
    bios = player_bios_shared() if bios is None else bios
    ovr_history = ovr_shared() if ovr_history is None else ovr_history
    current_ovr = {slug: entries[-1]["ovr"] for slug, entries in ovr_history.items() if entries}
    cur_season = _current_league_year()

    players = []
    for r in _load_csv(roster_path):
        slug = (r.get("SLUG") or "").strip()
        if not slug:
            continue
        bio = bios.get(slug, {})
        hold = (bio.get("cap_holds") or {}).get(cur_season)
        # UFA/RFA means "no signed contract, just a placeholder charge" -- so
        # it's only trustworthy when there's no real salary this season too.
        # A UFA/RFA entry alongside an actual salary is a stale leftover from
        # before the player re-signed (53 of these league-wide vs. 0 clean
        # current-season UFA/RFA holds, checked 2026-08-13); PLAYER_OPT /
        # TEAM_OPT / NON_GTD legitimately coexist with a salary (the pending
        # option's or non-guaranteed year's dollar figure) so those are kept.
        if hold in ("UFA", "RFA") and (bio.get("salaries") or {}).get(cur_season):
            hold = None
        players.append({
            "slug": slug,
            "name_raw": bio.get("name", "") or slug,
            "pos_list": bio.get("pos") or [],
            "ovr": current_ovr.get(slug),
            "type": bio.get("type") or "",
            "hold_type": hold,
            "salary": _parse_dollar((bio.get("salaries") or {}).get(cur_season)),
        })
    return players


def _fmt_ovr(ovr) -> str:
    return str(ovr) if ovr is not None else "—"


_ROSTER_TYPE_LABELS = {"two-way": "Two-Way Contracts", "draft-rights": "Draft Rights", "dead": "Dead Cap"}
_ROSTER_TYPE_ORDER = {"two-way": 0, "draft-rights": 1, "dead": 2}


def _depth_rows(players: list[dict], five: list[dict | None]) -> list[list[dict | None]]:
    """One list per DEPTH_SLOTS position: [starter, *bench], unpadded.
    Starters are `five` (see _starting_five); every other standard contract
    is bucketed by primary position (pos_list[0]) and sorted by OVR desc."""
    starter_pool = [p for p in players if p["type"] == "player"]
    started_ids = {id(p) for p in five if p is not None}

    by_pos: dict[str, list[dict]] = {slot: [] for slot in DEPTH_SLOTS}
    for p in starter_pool:
        if id(p) in started_ids:
            continue
        pos_list = p.get("pos_list") or []
        primary = pos_list[0] if pos_list and pos_list[0] in by_pos else None
        if primary is None:
            continue
        by_pos[primary].append(p)
    for slot in DEPTH_SLOTS:
        by_pos[slot].sort(key=lambda p: -(p["ovr"] or 0))

    return [[starter] + by_pos[slot] for slot, starter in zip(DEPTH_SLOTS, five)]


def roster_response(team_arg: str) -> dict:
    team = team_arg.strip().upper()
    if team not in TEAM_NAMES:
        return _error(f"Unknown team **{team_arg}**. Use a 3-letter abbreviation, e.g. `HOU`.")

    players = _roster_augmented(team)
    if not players:
        return _error(f"No roster on file for **{TEAM_NAMES[team]}**.")

    five, from_rotation = _starting_five(team, players)
    started_ids = {id(p) for p in five if p is not None}
    rows = _depth_rows(players, five)
    blocks = []
    for slot, row in zip(DEPTH_SLOTS, rows):
        starter, *reserves = row
        block = [f"**{slot}**", _player_line(starter, bold=True, salary=True) if starter
                 else "*(none eligible)*"]
        block += [_player_line(p, bold=False, salary=True) for p in reserves]
        blocks.append("\n".join(block))

    rest = sorted((p for p in players if p["type"] != "player" and id(p) not in started_ids),
                  key=lambda p: (_ROSTER_TYPE_ORDER.get(p["type"], 3), -(p["ovr"] or 0)))
    rest_by_type: dict[str, list[dict]] = {}
    for p in rest:
        rest_by_type.setdefault(p["type"], []).append(p)
    for t, plist in rest_by_type.items():
        block = [f"**{_ROSTER_TYPE_LABELS.get(t, t.title() or 'Other')}**"]
        block += [_player_line(p, bold=False, salary=True) for p in plist]
        blocks.append("\n".join(block))

    from .txn.caps import _compute_team_salary_ex_holds
    cur = _current_league_year()
    payroll = _compute_team_salary_ex_holds(team, player_bios_shared(), cur)
    desc = "\n\n".join(blocks) + f"\n\nPayroll {cur}: **${payroll / 1e6:.1f}M**"
    if len(desc) > 4090:
        desc = desc[:4080] + "\n…"

    embed = {
        "title": f"{TEAM_NAMES[team]} — Roster",
        "url": f"https://nbn.today/teams/{team}/",
        "color": TEAM_COLORS.get(team, NBN_BLUE),
        "description": desc,
        "footer": {"text": ("NBN roster · starters from the team's saved rotation" if from_rotation
                            else "NBN roster · projected starters (no saved rotation)")
                           + " · (UFA/RFA/PO/TO/NG) flags this season's pending option/hold status"},
    }
    return {"type": CHANNEL_MESSAGE, "data": {"embeds": [embed]}}


# ── /lineups ─────────────────────────────────────────────────────────────────
# Both teams' starting fives side by side, from today's rosters -- the same
# pick as /roster and the "Starting fives" cards on /preview. When the two
# teams have an upcoming game this season, it orients away/home off that game
# and links its preview page; otherwise the teams stay in the order given.

def _next_meeting(a: str, b: str) -> dict | None:
    from .schedule import _load
    from .league_time import league_today_str
    today = league_today_str()
    try:
        games = _load(_current_league_year())["games"]
    except Exception:
        logger.exception("could not read schedule")
        return None
    for g in games:  # stored sorted by date, then tip-off
        if g.get("date", "") >= today and {g.get("away_team"), g.get("home_team")} == {a, b}:
            return g
    return None


def _lineup_field(team: str, title: str) -> dict:
    players = _roster_augmented(team)
    if not players:
        return {"name": title, "value": "*Roster unavailable.*", "inline": True}
    five, from_rotation = _starting_five(team, players)
    lines = [f"`{slot:<2}` {_display_name(p['name_raw'])} — {_fmt_ovr(p['ovr'])}" if p
             else f"`{slot:<2}` —" for slot, p in zip(DEPTH_SLOTS, five)]
    ovrs = [float(p["ovr"]) for p in five if p and p.get("ovr") is not None]
    if ovrs:
        lines.append(f"*Avg OVR {sum(ovrs) / len(ovrs):.1f}*")
    label = "starters" if from_rotation else "projected starters"
    return {"name": f"{title} {label}", "value": "\n".join(lines), "inline": True}


def lineups_response(t1_arg: str, t2_arg: str) -> dict:
    t1, t2 = t1_arg.strip().upper(), t2_arg.strip().upper()
    for raw, t in ((t1_arg, t1), (t2_arg, t2)):
        if t not in TEAM_NAMES:
            return _error(f"Unknown team **{raw}**. Use a 3-letter abbreviation, e.g. `HOU`.")
    if t1 == t2:
        return _error("Pick two different teams.")

    game = _next_meeting(t1, t2)
    if game:
        from datetime import date as _date
        away, home = game["away_team"], game["home_team"]
        day = _date.fromisoformat(game["date"]).strftime("%a %b %-d")
        tip = f" · {game['time_et']} ET" if game.get("time_et") else ""
        desc = f"Next meeting: **{day}{tip}**"
        url = f"https://nbn.today/preview/?away={away}&home={home}&date={game['date']}"
        title = f"{away} @ {home} — Starting Lineups"
    else:
        away, home = t1, t2
        desc = "No upcoming game between these two on this season's schedule."
        url = f"https://nbn.today/teams/{home}/"
        title = f"{away} vs {home} — Starting Lineups"

    embed = {
        "title": title,
        "url": url,
        "color": TEAM_COLORS.get(home, NBN_BLUE),
        "description": desc,
        "fields": [_lineup_field(away, away), _lineup_field(home, home)],
        "footer": {"text": "From today's rosters and ratings · a team's saved rotation when it has one, "
                           "otherwise projected from positions + OVR"},
    }
    return {"type": CHANNEL_MESSAGE, "data": {"embeds": [embed]}}


# ── /awards ───────────────────────────────────────────────────────────────────

# (csv award name, display label, emoji) in the order they should be listed.
_AWARD_ORDER = [
    ("Champion",                     "Champion",   "🏆"),
    ("Most Valuable Player",         "MVP",        "⭐"),
    ("Defensive Player of the Year", "DPOY",       "🛡️"),
    ("Rookie of the Year",           "ROY",        "🌟"),
    ("Sixth Man of the Year",        "6MOY",       "🔥"),
    ("Most Improved Player",         "MIP",        "📈"),
    ("All-NBN First Team",           "All-NBN 1st", "🏅"),
    ("All-NBN Second Team",          "All-NBN 2nd", "🏅"),
    ("All-NBN Third Team",           "All-NBN 3rd", "🏅"),
    ("All-Defense",                  "All-Defense", "🔒"),
    ("All-Star",                     "All-Star",   "🌠"),
    ("All-Rookie",                   "All-Rookie", "🍼"),
]


def _clean_season(s: str) -> str:
    return s.replace(" Playoffs", "")


def awards_response(query: str) -> dict:
    resolved = resolve_player(query)
    if isinstance(resolved, dict):
        return _error(resolved["error"])
    slug, name = resolved

    seasons_by_award: dict[str, list[str]] = {}
    for r in _load_csv(AWARDS_CSV):
        if (r.get("SLUG") or "").strip() == slug:
            seasons_by_award.setdefault(r.get("AWARD", ""), []).append(
                _clean_season(r.get("SEASON", "")))

    if not seasons_by_award:
        return _error(f"No awards on record for **{name}**.")

    lines = []
    for award, label, emoji in _AWARD_ORDER:
        seasons = sorted(set(seasons_by_award.get(award, [])))
        if not seasons:
            continue
        n = len(seasons)
        count = f"{n}× " if n > 1 else ""
        lines.append(f"{emoji} {count}{label} ({', '.join(seasons)})")

    meta_rows = [r for r in _load_csv(SEASONS_CSV) if (r.get("SLUG") or "").strip() == slug]
    return _player_embed(slug, name, meta_rows, "\n".join(lines), "NBN honors")


# ── /team ─────────────────────────────────────────────────────────────────────

_TEAM_COLS = [("PLAYER", True), ("G", False), ("PPG", False), ("RPG", False),
              ("APG", False), ("SPG", False), ("BPG", False)]


def _team_header(team: str, season: str) -> str:
    """Record / seed / margin line from data/{abbr}-seasons.csv, or '' if absent."""
    path = DERIVED_DIR / "data" / f"{team.lower()}-seasons.csv"
    row = next((r for r in _load_csv(path) if r.get("SEASON") == season), None)
    if not row:
        return ""
    try:
        pct = f"{float(row['PCT']):.3f}".lstrip("0")
    except (ValueError, KeyError):
        pct = row.get("PCT", "")
    badges = ""
    if str(row.get("FOTY")).upper() == "TRUE":
        badges += " · 🏆 FOTY"
    if str(row.get("COTY")).upper() == "TRUE":
        badges += " · 🧠 COTY"
    line1 = f"**{row.get('W')}–{row.get('L')}** ({pct}) · {row.get('SEED')} · {row.get('PLAYOFF_RESULT')}{badges}"
    diff = _to_num(row.get("DIFF"))
    line2 = f"{row.get('PPG')} PPG · {row.get('OPPG')} OPP · {diff:+.1f} DIFF"
    return f"{line1}\n{line2}"


def team_response(team_arg: str, season_arg: str) -> dict:
    team = team_arg.strip().upper()
    if team not in TEAM_NAMES:
        return _error(f"Unknown team **{team_arg}**. Use a 3-letter abbreviation, e.g. `HOU`.")

    team_rows = [r for r in _load_csv(SEASONS_CSV) if r.get("TEAM") == team]
    seasons = sorted({r["SEASON"] for r in team_rows if r.get("SEASON") and r["SEASON"] != "NA"},
                     key=_season_sort_key)
    if not seasons:
        return _error(f"No stats on record for **{TEAM_NAMES[team]}**.")

    season = season_arg.strip() or seasons[-1]
    players = [r for r in team_rows if r.get("SEASON") == season]
    if not players:
        return _error(f"No **{team}** roster for **{season}**. "
                      f"Seasons on record: {', '.join(seasons)}.")

    players.sort(key=lambda r: -_to_num(r.get("PTS")))
    data_rows = []
    for r in players:
        g = _to_num(r.get("G")) or 1
        data_rows.append([
            _short_name(r.get("PLAYER", "")),
            str(int(_to_num(r.get("G")))),
            f"{_to_num(r.get('PTS'))/g:.1f}",
            f"{_to_num(r.get('REB'))/g:.1f}",
            f"{_to_num(r.get('AST'))/g:.1f}",
            f"{_to_num(r.get('STL'))/g:.1f}",
            f"{_to_num(r.get('BLK'))/g:.1f}",
        ])

    header = _team_header(team, season)
    desc = (header + "\n\n" if header else "") + "```\n" + _grid(_TEAM_COLS, data_rows) + "\n```"
    if len(desc) > 4090:
        desc = desc[:4080] + "\n…"

    embed = {
        "title": f"{TEAM_NAMES[team]} — {season}",
        "url": f"https://nbn.today/teams/{team}/",
        "color": TEAM_COLORS.get(team, NBN_BLUE),
        "description": desc,
        "footer": {"text": "NBN team season · per-game averages"},
    }
    return {"type": CHANNEL_MESSAGE, "data": {"embeds": [embed]}}


def _embed(title, description, color=NBN_BLUE, url=None, footer=None):
    if len(description) > 4090:
        description = description[:4080] + "\n…"
    e = {"title": title, "color": color, "description": description}
    if url:
        e["url"] = url
    if footer:
        e["footer"] = {"text": footer}
    return {"type": CHANNEL_MESSAGE, "data": {"embeds": [e]}}


def _norm_season(s: str) -> str:
    """Accept '25-26' as-is, or a 4-digit year like 2026 -> '25-26'."""
    s = (s or "").strip()
    if re.fullmatch(r"\d{4}", s):
        y = int(s)
        return season_starting(y - 1)
    return s


# ── /leaders ──────────────────────────────────────────────────────────────────

def leaders_response(stat_arg: str, season_arg: str, team_arg: str,
                     kind: str = "reg", mode: str = "total") -> dict:
    """Top 10 for one stat. `season_arg` is a season, `all` for all-time, or
    empty for the latest season on record; `mode` is `total` or `pg` (per
    game, with a games floor so a two-game cameo can't lead); `kind` is `reg`
    or `playoffs`."""
    stat = (stat_arg or "PTS").strip().upper()
    if stat not in LEADER_STATS:
        stat = "PTS"
    playoffs = kind == "playoffs"
    rows = _load_csv(PLAYOFFS_CSV if playoffs else SEASONS_CSV)
    seasons = sorted({r.get("SEASON") for r in rows if r.get("SEASON")}, key=_season_sort_key)
    arg = (season_arg or "").strip().lower()
    all_time = arg in ("all", "all-time", "alltime", "career")
    season = "" if all_time else (_norm_season(season_arg) if arg else (seasons[-1] if seasons else ""))
    team = (team_arg or "").strip().upper()
    if team and team not in TEAM_NAMES:
        return _error(f"Unknown team **{team_arg}**. Use a 3-letter abbreviation, e.g. `HOU`.")
    if season and season not in seasons:
        return _error(f"No {'playoff ' if playoffs else ''}stats for **{season}**.")

    agg: dict[str, list] = {}  # slug -> [short_name, total, games]
    for r in rows:
        if season and r.get("SEASON") != season:
            continue
        if team and r.get("TEAM") != team:
            continue
        slug = (r.get("SLUG") or "").strip()
        if not slug:
            continue
        e = agg.setdefault(slug, [_short_name(r.get("PLAYER", "")), 0.0, 0.0])
        e[1] += _to_num(r.get(stat))
        e[2] += _to_num(r.get("G"))

    if not agg:
        scope = " / ".join(x for x in (season, team) if x) or "those filters"
        return _error(f"No data for {scope}.")

    per_game = mode == "pg"
    floor = 0
    if per_game:
        if all_time:
            floor = 25 if playoffs else 150
        else:
            floor = max(1, round(max(e[2] for e in agg.values()) * (0.3 if playoffs else 0.5)))
        pool = [(nm, tot / g, g) for nm, tot, g in agg.values() if g >= floor and g]
    else:
        pool = [(nm, tot, g) for nm, tot, g in agg.values()]
    if not pool:
        return _error("Nobody has played enough games to qualify yet.")
    ranked = sorted(pool, key=lambda x: -x[1])[:10]
    fmt = (lambda v: f"{v:.1f}") if per_game else (lambda v: f"{int(v):,}")
    data_rows = [[f"{i+1}.", nm, str(int(g)), fmt(v)] for i, (nm, v, g) in enumerate(ranked)]
    label = stat + ("/G" if per_game else "")
    table = _grid([("#", True), ("PLAYER", True), ("G", False), (label, False)], data_rows)

    scope = "All-Time" if all_time else season
    title = f"{scope}{' ' + team if team else ''} {'Playoff ' if playoffs else ''}{LEADER_STATS[stat]} Leaders"
    foot = ("per game" + (f", min {floor} games" if floor > 1 else "")) if per_game else "totals"
    return _embed(title, "```\n" + table + "\n```",
                  color=TEAM_COLORS.get(team, NBN_BLUE),
                  url="https://nbn.today/stats/totals/",
                  footer=f"NBN leaders · {'playoffs' if playoffs else 'regular season'} {foot}")


# ── /compare ──────────────────────────────────────────────────────────────────

def compare_response(p1: str, p2: str, season_arg: str) -> dict:
    r1, r2 = resolve_player(p1), resolve_player(p2)
    if isinstance(r1, dict):
        return _error(r1["error"])
    if isinstance(r2, dict):
        return _error(r2["error"])
    (slug1, name1), (slug2, name2) = r1, r2
    season = _norm_season(season_arg)

    def gather(slug):
        rows = [r for r in _load_csv(SEASONS_CSV)
                if (r.get("SLUG") or "").strip() == slug
                and (not season or r.get("SEASON") == season)]
        return _sum_rows(rows), rows

    a1, rows1 = gather(slug1)
    a2, rows2 = gather(slug2)
    when = f" in {season}" if season else ""
    if not rows1:
        return _error(f"No stats for **{name1}**{when}.")
    if not rows2:
        return _error(f"No stats for **{name2}**{when}.")

    def pg(a, f):
        return f"{a[f] / (a['G'] or 1):.1f}"

    metrics = [
        ("G",   str(int(a1["G"])),              str(int(a2["G"]))),
        ("PPG", pg(a1, "PTS"),                  pg(a2, "PTS")),
        ("RPG", pg(a1, "REB"),                  pg(a2, "REB")),
        ("APG", pg(a1, "AST"),                  pg(a2, "AST")),
        ("SPG", pg(a1, "STL"),                  pg(a2, "STL")),
        ("BPG", pg(a1, "BLK"),                  pg(a2, "BLK")),
        ("FG%", _pct(a1, "FGM", "FGA"),         _pct(a2, "FGM", "FGA")),
        ("3P%", _pct(a1, "3PM", "3PA"),         _pct(a2, "3PM", "3PA")),
        ("FT%", _pct(a1, "FTM", "FTA"),         _pct(a2, "FTM", "FTA")),
    ]
    n1, n2 = _short_name(name1), _short_name(name2)
    table = _grid([("", True), (n1, False), (n2, False)], [list(m) for m in metrics])
    title = f"{name1} vs {name2} — {season if season else 'career'}"
    return _embed(title, "```\n" + table + "\n```",
                  footer="NBN compare · per-game averages")


# ── /standings ────────────────────────────────────────────────────────────────

def standings_response(season_arg: str) -> dict:
    rows = _load_csv(STANDINGS_CSV)
    seasons = sorted({r["SEASON"] for r in rows if r.get("SEASON")}, key=_season_sort_key)
    if not seasons:
        return _error("No standings on record.")
    season = _norm_season(season_arg) or seasons[-1]
    srows = [r for r in rows if r.get("SEASON") == season]
    if not srows:
        return _error(f"No standings for **{season}**. Seasons on record: {', '.join(seasons)}.")

    conf: dict[str, list] = {}
    for r in srows:
        c = (r.get("SEED") or "?-").split("-")[0]
        conf.setdefault(c, []).append(r)

    live = season == seasons[-1] and season == _current_league_year()
    streaks, odds = (_live_standings_extras(season) if live else ({}, {}))

    parts = []
    for c in ("East", "West"):
        teams = conf.get(c)
        if not teams:
            continue
        teams.sort(key=lambda r: int(r.get("SEED_NUM") or 999))
        lead = teams[0]
        lw, ll = int(_to_num(lead.get("W"))), int(_to_num(lead.get("L")))
        data = []
        for r in teams:
            w, l = int(_to_num(r.get("W"))), int(_to_num(r.get("L")))
            gb = ((lw - w) + (l - ll)) / 2
            row = [f"{r.get('SEED_NUM')}.", r.get("TEAM"), f"{w}-{l}",
                   "–" if gb == 0 else f"{gb:g}"]
            if live:
                row += [streaks.get(r.get("TEAM"), ""), odds.get(r.get("TEAM"), "")]
            data.append(row)
        cols = [("#", True), ("TM", True), ("W-L", False), ("GB", False)]
        if live:
            cols += [("STRK", False), ("PO%", False)]
        parts.append(f"**{c}ern Conference**\n```\n" + _grid(cols, data) + "\n```")

    foot = "NBN standings" + (" · PO% from the playoff-odds model" if live and odds else "")
    return _embed(f"Standings — {season}", "\n".join(parts),
                  url="https://nbn.today/standings/", footer=foot)


def _live_standings_extras(season: str) -> tuple[dict, dict]:
    """Each team's current streak (`W3`) and playoff odds (`87%`), both
    best-effort: a missing odds run or game index leaves the column blank."""
    streaks, odds = {}, {}
    try:
        from .game_highs import get_index
        from .tonight import season_results, streak
        results = season_results(get_index()[0], season)
        for t in TEAM_NAMES:
            k, n = streak(results, t)
            if k:
                streaks[t] = f"{k}{n}"
    except Exception:
        logger.exception("standings: streaks unavailable")
    try:
        from .playoff_odds import CURRENT_FILE as ODDS_FILE
        run = _load_json(ODDS_FILE, None)
        if run and run.get("season") == season:
            for t in run.get("teams", []):
                p = t.get("playoffs")
                odds[t["team"]] = (">99%" if 0.995 <= p < 1 else "<1%" if 0 < p < 0.005
                                   else f"{round(p * 100)}%")
    except Exception:
        logger.exception("standings: odds unavailable")
    return streaks, odds


# ── /playoff-series ───────────────────────────────────────────────────────────

def _series_games_and_leaders(season: str, a: str, b: str) -> tuple[str, str]:
    """Game-by-game scores (team `a` first) and series P/R/A leaders from the
    raw playoff box scores in NBS_DATA_DIR. Returns ('', '') if unavailable."""
    yy = season.split("-")[-1]
    path = DATA_DIR / f"allstats-playoffs-{yy}.csv"
    if not path.exists():
        return "", ""
    rows = [r for r in _load_csv(path) if {r.get("TEAM"), r.get("OPP_TEAM")} == {a, b}]
    if not rows:
        return "", ""

    # One line per game, from team `a`'s perspective.
    games: dict[str, tuple[int, int]] = {}
    for r in rows:
        if r.get("TEAM") != a:
            continue
        g = r.get("GAME", "")
        if g not in games:
            games[g] = (int(_to_num(r.get("TEAM_PTS"))), int(_to_num(r.get("OPP_TEAM_PTS"))))
    glines = []
    for g in sorted(games, key=lambda x: int(x) if x.isdigit() else 0):
        ap, bp = games[g]
        glines.append(f"G{g}  {a} {ap:>3} – {bp:<3} {b}")
    games_str = "\n".join(glines)

    # Series totals per player, then top 3 in each category.
    agg: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (r.get("PLAYER", ""), r.get("TEAM", ""))
        e = agg.setdefault(key, {"P": 0.0, "R": 0.0, "A": 0.0})
        e["P"] += _to_num(r.get("P"))
        e["R"] += _to_num(r.get("R"))
        e["A"] += _to_num(r.get("A"))

    data_rows = []
    for label, key in (("PTS", "P"), ("REB", "R"), ("AST", "A")):
        top = sorted(agg.items(), key=lambda kv: -kv[1][key])[:3]
        for i, ((pl, tm), v) in enumerate(top):
            data_rows.append([label if i == 0 else "", _short_name(pl), tm, str(int(v[key]))])
    leaders_str = _grid([("", True), ("PLAYER", True), ("TM", True), ("TOT", False)], data_rows)
    return games_str, leaders_str


def playoff_series_response(year_arg: str, t1_arg: str, t2_arg: str) -> dict:
    season = _norm_season(year_arg)
    a, b = t1_arg.strip().upper(), t2_arg.strip().upper()
    for t, raw in ((a, t1_arg), (b, t2_arg)):
        if t not in TEAM_NAMES:
            return _error(f"Unknown team **{raw}**. Use a 3-letter abbreviation, e.g. `HOU`.")
    if a == b:
        return _error("Pick two different teams.")

    row = next((r for r in _load_csv(BRACKETS_CSV)
                if r.get("SEASON") == season and {r.get("T1"), r.get("T2")} == {a, b}), None)
    if not row:
        return _error(f"No playoff series between **{a}** and **{b}** in **{season}**.")

    t1, t2 = row["T1"], row["T2"]
    w1, w2 = int(_to_num(row["T1_W"])), int(_to_num(row["T2_W"]))
    winner = row["WINNER"]
    if winner == t1:
        wt, lt, ws, ls, wseed, lseed = t1, t2, w1, w2, row["T1_SEED"], row["T2_SEED"]
    else:
        wt, lt, ws, ls, wseed, lseed = t2, t1, w2, w1, row["T2_SEED"], row["T1_SEED"]

    rd = ROUND_NAMES.get(str(row.get("ROUND")), f"Round {row.get('ROUND')}")
    desc = (f"**{TEAM_NAMES[wt]}** ({wseed}) def. **{TEAM_NAMES[lt]}** ({lseed})\n"
            f"Series: **{ws}–{ls}** · {rd}")

    games_str, leaders_str = _series_games_and_leaders(season, a, b)
    if games_str:
        desc += f"\n\n**Games**\n```\n{games_str}\n```"
    if leaders_str:
        desc += f"\n**Series Leaders**\n```\n{leaders_str}\n```"

    return _embed(f"{a} vs {b} — {season} {rd}", desc,
                  color=TEAM_COLORS.get(winner, NBN_BLUE),
                  url=f"https://nbn.today/teams/{winner}/",
                  footer="NBN playoff series")


# ── /balances ─────────────────────────────────────────────────────────────────

def _money(v) -> str:
    return f"{int(round(v)):,}"


def balances_response() -> dict:
    # The site's one net worth (routers/nbyen.py): wallet + everything held.
    from .nbyen import net_worth_rows
    rows = [r for r in net_worth_rows() if r["net_worth"] > 0][:10]
    if not rows:
        return _error("No NB¥ balances on record yet.")
    data = [[f"{i+1}.", r["name"], _money(r["net_worth"]), _money(r["balance"]),
             _money(r["net_worth"] - r["balance"])]
            for i, r in enumerate(rows)]
    table = _grid([("#", True), ("MEMBER", True), ("NET", False), ("CASH", False), ("HELD", False)], data)
    return _embed("💰 NB¥ Net Worth", "```\n" + table + "\n```",
                  footer="NBN economy · cash + stocks, futures and open bets")


# ── /h2h ──────────────────────────────────────────────────────────────────────

def _h2h_cell(path, a: str, b: str):
    row = next((r for r in _load_csv(path) if r.get("TEAM") == a), None)
    return (row.get(b) or "").strip() if row else ""


def _h2h_line(label: str, a: str, b: str, rec: str) -> str:
    if not rec:
        return f"{label}: no games"
    w, _, l = rec.partition("-")
    wi, li = int(_to_num(w)), int(_to_num(l))
    if wi > li:
        verdict = f"**{a} leads {wi}–{li}**"
    elif li > wi:
        verdict = f"**{b} leads {li}–{wi}**"
    else:
        verdict = f"tied {wi}–{li}"
    return f"{label}: {verdict}"


def _format_series_row(row) -> str:
    """'20-21 First Round: ATL def. BKN 4–0'"""
    season  = row.get("SEASON", "?")
    rd      = ROUND_NAMES.get(str(row.get("ROUND", "")), f"Round {row.get('ROUND')}")
    winner  = row.get("WINNER", "")
    t1, t2  = row.get("T1", ""), row.get("T2", "")
    w1, w2  = int(_to_num(row.get("T1_W", 0))), int(_to_num(row.get("T2_W", 0)))
    if winner == t1:
        loser, ww, lw = t2, w1, w2
    else:
        loser, ww, lw = t1, w2, w1
    return f"{season} {rd}: {winner} def. {loser} {ww}–{lw}"


def _playoff_series_block(series_rows) -> str:
    """Header line + one line per series, sorted chronologically."""
    rows = sorted(series_rows,
                  key=lambda r: (_season_sort_key(r.get("SEASON", "")), int(r.get("ROUND", 0))))
    n    = len(rows)
    noun = "series" if n == 1 else "series"
    header = f"Playoffs — {n} {noun}:"
    lines  = [_format_series_row(r) for r in rows]
    return header + "\n" + "\n".join(lines)


def h2h_response(t1_arg: str, t2_arg: str) -> dict:
    a, b = t1_arg.strip().upper(), t2_arg.strip().upper()
    # Auto-detect: if either arg isn't a known team abbr, try member H2H
    if a not in TEAM_NAMES or b not in TEAM_NAMES:
        return h2h_members_response(t1_arg, t2_arg)
    if a == b:
        return _error("Pick two different teams.")

    reg_line = _h2h_line("Regular season", a, b, _h2h_cell(H2H_CSV, a, b))
    series   = [r for r in _load_csv(BRACKETS_CSV) if {r.get("T1"), r.get("T2")} == {a, b}]
    po_block = _playoff_series_block(series) if series else "Playoffs: no series"

    desc = reg_line + "\n\n" + po_block
    return _embed(f"{a} vs {b} — all-time", desc,
                  color=TEAM_COLORS.get(a, NBN_BLUE), footer="NBN head-to-head")


def _load_all_games():
    """Load allstats CSVs; one entry per actual game (not per team-game row).

    Each game appears twice in the raw CSVs (once per team). We deduplicate using
    a canonical key of (date, sorted team pair, gametype) so the matching loop in
    h2h_members_response never counts the same game twice.
    """
    seen = set()
    games = []
    for path in sorted(DATA_DIR.glob(ALLSTATS_GLOB)):
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                team = (row.get("TEAM") or "").strip()
                opp  = (row.get("OPP") or "").strip().lstrip("@")
                wl   = (row.get("WL") or "").strip()
                dt   = (row.get("DATE") or "").strip()
                gt   = (row.get("gametype") or "REG").strip()
                if not (team and opp and wl and dt):
                    continue
                # Canonical key: sort the two teams so each real game is stored once
                pair = tuple(sorted([team, opp]))
                key  = (dt, pair, gt)
                if key not in seen:
                    seen.add(key)
                    games.append((dt, team, opp, wl, gt))
    return games


def _tenures_for_member(name: str):
    """Return list of (team_upper, start_str, end_str) from members.json tenures."""
    member = load_members().get(name, {})
    result = []
    for t in member.get("tenures", []):
        team = (t.get("team") or "").strip().upper()
        start = (t.get("start") or "").strip()
        end   = (t.get("end") or "").strip() or "9999-12-31"
        if team and start:
            result.append((team, start, end))
    return result


def _resolve_member_fuzzy(arg: str):
    """Case-insensitive exact then fuzzy member name match. Returns (name, error_dict)."""
    al = (arg or "").strip().lower()
    members = load_members()
    # exact
    exact = next((n for n in members if n.lower() == al), None)
    if exact:
        return exact, None
    # fuzzy
    close = get_close_matches(al, [n.lower() for n in members], n=5, cutoff=0.6)
    if close:
        suggestions = [n for n in members if n.lower() in close][:5]
        return None, _error(f"No exact match for **{arg}**. Did you mean: "
                            + ", ".join(suggestions) + "?")
    return None, _error(f"Unknown member **{arg}**.")


def _season_playoff_date(season: str) -> str:
    """Return a representative playoff date for a season string like '20-21' → '2021-06-01'."""
    end_yy = (season.split("-")[-1] or "").strip()
    if len(end_yy) == 2:
        century = "19" if int(end_yy) > 50 else "20"
        return f"{century}{end_yy}-06-01"
    return f"{end_yy}-06-01"


def h2h_members_response(m1_arg: str, m2_arg: str) -> dict:
    m1_name, err = _resolve_member_fuzzy(m1_arg)
    if err:
        return err
    m2_name, err = _resolve_member_fuzzy(m2_arg)
    if err:
        return err
    if m1_name == m2_name:
        return _error("Pick two different members.")

    tenures1 = _tenures_for_member(m1_name)
    tenures2 = _tenures_for_member(m2_name)
    if not tenures1:
        return _error(f"**{m1_name}** has no tenure data.")
    if not tenures2:
        return _error(f"**{m2_name}** has no tenure data.")

    reg_w = reg_l = 0
    for dt, team, opp, wl, gt in _load_all_games():
        is_playoff = gt not in ("REG", "REGULAR", "")
        if is_playoff:
            continue
        m1_team = next((t for t, s, e in tenures1 if t == team and s <= dt <= e), None)
        m2_opp  = next((t for t, s, e in tenures2 if t == opp  and s <= dt <= e), None)
        if m1_team and m2_opp:
            if wl == "W": reg_w += 1
            elif wl == "L": reg_l += 1
            continue
        m2_team = next((t for t, s, e in tenures2 if t == team and s <= dt <= e), None)
        m1_opp  = next((t for t, s, e in tenures1 if t == opp  and s <= dt <= e), None)
        if m2_team and m1_opp:
            if wl == "W": reg_l += 1
            elif wl == "L": reg_w += 1

    # Playoff series from brackets, filtered by tenure
    po_series = []
    for row in _load_csv(BRACKETS_CSV):
        season  = row.get("SEASON", "")
        pd_date = _season_playoff_date(season)
        t1, t2  = row.get("T1", ""), row.get("T2", "")
        m1_t1 = next((t for t, s, e in tenures1 if t == t1 and s <= pd_date <= e), None)
        m2_t2 = next((t for t, s, e in tenures2 if t == t2 and s <= pd_date <= e), None)
        m2_t1 = next((t for t, s, e in tenures2 if t == t1 and s <= pd_date <= e), None)
        m1_t2 = next((t for t, s, e in tenures1 if t == t2 and s <= pd_date <= e), None)
        if (m1_t1 and m2_t2) or (m2_t1 and m1_t2):
            po_series.append(row)

    if reg_w + reg_l + len(po_series) == 0:
        return _error(f"No games found between **{m1_name}** and **{m2_name}** during overlapping tenures.")

    def fmt_reg(w, l):
        if w + l == 0:
            return "Regular season: no games"
        if w > l:   verdict = f"**{m1_name} leads {w}–{l}**"
        elif l > w: verdict = f"**{m2_name} leads {l}–{w}**"
        else:       verdict = f"tied {w}–{l}"
        return f"Regular season: {verdict}"

    desc = fmt_reg(reg_w, reg_l)
    if po_series:
        desc += "\n\n" + _playoff_series_block(po_series)
    elif reg_w + reg_l > 0:
        desc += "\n\nPlayoffs: no series"

    return _embed(f"{m1_name} vs {m2_name} — all-time", desc, footer="NBN head-to-head")


def mh2h_response(discord_id1: str, discord_id2: str) -> dict:
    """Member H2H via Discord user IDs (resolved from type-6 user options)."""
    m1 = member_by_discord_id(discord_id1)
    m2 = member_by_discord_id(discord_id2)
    if not m1:
        return _error("First user isn't linked to an NBN member. Ask an admin to `/link` them.")
    if not m2:
        return _error("Second user isn't linked to an NBN member. Ask an admin to `/link` them.")
    return h2h_members_response(m1, m2)


# ── /nbntv-schedule ───────────────────────────────────────────────────────────

NBNTV_SCHEDULE_LIMIT = 15


def nbntv_schedule_response() -> dict:
    """Upcoming games the stream committee has flagged as streams (`stream` on
    the schedule, set from /committees/stream or bought with NB¥). Reads the
    current league year's schedule only."""
    from datetime import date as _date
    from .schedule import _load, _public
    from .league_time import league_today_str

    season = _current_league_year()
    today = league_today_str()
    games = [_public(g) for g in _load(season)["games"]
             if g.get("stream") and g["date"] >= today]
    if not games:
        return _embed("📺 NBNTV Schedule", "No upcoming streams are scheduled.",
                      url="https://nbn.today/calendar")
    shown = games[:NBNTV_SCHEDULE_LIMIT]
    rows = []
    for g in shown:
        day = _date.fromisoformat(g["date"]).strftime("%a %b %-d")
        who = g["streamer"] or "TBD"
        if g["stream_buyer"]:
            who += f" (bought: {g['stream_buyer']})"
        rows.append([day, g.get("time_et") or "", f"{g['away_team']} @ {g['home_team']}", who])
    table = _grid([("DATE", True), ("ET", False), ("GAME", True), ("STREAMER", True)], rows)
    desc = "```\n" + table + "\n```"
    extra = len(games) - len(shown)
    if extra > 0:
        desc += f"\n+{extra} more on [the calendar](https://nbn.today/calendar)"
    return _embed("📺 NBNTV Schedule", desc, url="https://nbn.today/calendar",
                  footer=f"{season} · upcoming streams")


# ── /champions ────────────────────────────────────────────────────────────────

def champions_response() -> dict:
    champ, ru = {}, {}
    for r in _load_csv(STANDINGS_CSV):
        if r.get("PLAYOFF_RESULT") == "Champion":
            champ[r["SEASON"]] = r["TEAM"]
        elif r.get("PLAYOFF_RESULT") == "Runner-Up":
            ru[r["SEASON"]] = r["TEAM"]
    if not champ:
        return _error("No champions on record.")
    seasons = sorted(champ, key=_season_sort_key, reverse=True)
    data = [[s, champ[s], ru.get(s, "—")] for s in seasons]
    table = _grid([("SEASON", True), ("CHAMP", True), ("RUNNER-UP", True)], data)
    return _embed("🏆 NBN Champions", "```\n" + table + "\n```", footer="NBN history")


# ── Identity linking + economy (/whoami /link /balance /tip) ───────────────────

def _ephemeral(content: str) -> dict:
    return {"type": CHANNEL_MESSAGE, "data": {"content": content, "flags": EPHEMERAL}}


def member_by_discord_id(did: str):
    """Reverse-lookup a Discord user id -> NBN member name, or None."""
    if not did:
        return None
    for name, m in load_members().items():
        if str(m.get("discord_id") or "") == str(did):
            return name
    return None


def _is_discord_admin(did: str) -> bool:
    if did and DISCORD_ADMIN_ID and str(did) == str(DISCORD_ADMIN_ID):
        return True
    name = member_by_discord_id(did)
    return bool(name) and "admin" in (load_members().get(name, {}).get("roles", []))


def whoami_response(invoker: dict) -> dict:
    did = invoker.get("id", "")
    member = member_by_discord_id(did)
    line = f"Discord ID: `{did}`"
    if member:
        return _ephemeral(f"{line}\nLinked to NBN member: **{member}**")
    return _ephemeral(f"{line}\nNot linked yet — an admin can link you with "
                      f"`/link member:<your-name> user:@you`.")


def link_response(invoker: dict, member_arg: str, target_id: str) -> dict:
    if not _is_discord_admin(invoker.get("id", "")):
        return _error("Only an admin can link Discord accounts to members.")
    member = (member_arg or "").strip()
    if not member or not target_id:
        return _error("Usage: `/link member:<name> user:@discorduser`")
    with _members_lock:
        members = load_members()
        if member not in members:
            return _error(f"Unknown member **{member}**.")
        # One Discord user maps to one member: drop the id from any other member.
        for n, m in members.items():
            if n != member and str(m.get("discord_id") or "") == str(target_id):
                m.pop("discord_id", None)
        members[member]["discord_id"] = str(target_id)
        save_members(members)
    return _ephemeral(f"✅ Linked <@{target_id}> to NBN member **{member}**.")


def balance_response(invoker: dict) -> dict:
    member = member_by_discord_id(invoker.get("id", ""))
    if not member:
        return _ephemeral("You're not linked to a member yet. Run `/whoami`, then ask "
                          "an admin to `/link` you.")
    bal = json.loads(BALANCES_JSON.read_text()).get(member, 0) if BALANCES_JSON.exists() else 0
    return _ephemeral(f"💰 **{member}** — NB¥{bal:,.2f}")


def token_response(invoker: dict) -> dict:
    member = member_by_discord_id(invoker.get("id", ""))
    if not member:
        return _ephemeral("You're not linked to a member yet. Run `/whoami`, then ask "
                          "an admin to `/link` you.")
    token = load_members().get(member, {}).get("token")
    if not token:
        return _ephemeral(f"**{member}** has no API token on file. Ask an admin to set one up.")
    logger.info("discord: /token issued to member=%s discord_id=%s", member, invoker.get("id", ""))
    return _ephemeral(f"🔑 **{member}**'s API token:\n`{token}`\n"
                      f"Keep this private — anyone with it can act as you.")


def tip_response(invoker: dict, target_id: str, amount_arg: str, message: str) -> dict:
    sender = member_by_discord_id(invoker.get("id", ""))
    if not sender:
        return _error("You're not linked to a member. Ask an admin to `/link` you first.")
    if not target_id:
        return _error("Pick someone to tip with the `user` option.")
    recipient = member_by_discord_id(target_id)
    if not recipient:
        return _error("That user isn't linked to an NBN member yet.")
    try:
        amount = int(str(amount_arg))
    except ValueError:
        return _error("Amount must be a whole number.")
    try:
        perform_tip(sender, recipient, float(amount), message)
    except TipError as e:
        return _error(str(e))
    msg = f"💸 **{sender}** tipped **{recipient}** NB¥{amount:,}!"
    if message.strip() and amount >= 25:
        msg += f"\n_{message.strip()}_"
    return {"type": CHANNEL_MESSAGE, "data": {"content": msg}}


def _resolve_member_name(arg: str):
    al = (arg or "").strip().lower()
    return next((name for name in load_members() if name.lower() == al), None)


def trades_response(invoker: dict, member_arg: str) -> dict:
    if member_arg.strip():
        member = _resolve_member_name(member_arg)
        if not member:
            return _error(f"Unknown member **{member_arg}**.")
    else:
        member = member_by_discord_id(invoker.get("id", ""))
        if not member:
            return _error("You're not linked. Use `/trades member:<name>` or ask an "
                          "admin to `/link` you.")

    data = compute_member_pnl(member)
    positions = data["positions"]
    if not positions:
        return _error(f"No NBN Wall Street activity for **{member}**.")

    sign = lambda v: f"{v:+,.0f}"
    rows = [[p["team"] + ("•" if p["open"] else ""), sign(p["realized"]), sign(p["unrealized"])]
            for p in positions[:15]]
    table = _grid([("STOCK", True), ("REAL", False), ("UNREAL", False)], rows)
    tr, tu = data["total_realized"], data["total_unrealized"]
    summary = f"**Realized {sign(tr)} · Unrealized {sign(tu)} · Net {sign(tr + tu)}** NB¥"
    desc = summary + "\n```\n" + table + "\n```\n• = currently held"
    return _embed(f"{member} — Wall Street P&L", desc,
                  color=GREEN if (tr + tu) >= 0 else RED,
                  footer="NBN economy · realized vs unrealized")


# ── /help ─────────────────────────────────────────────────────────────────────

# ── Command dispatch ──────────────────────────────────────────────────────────

def dispatch(data: dict, invoker: dict, channel_id: str = "") -> dict:
    """Answer one command. The table of commands is `discord_commands.COMMANDS`."""
    from .discord_commands import dispatch as _dispatch
    return _with_link_button(_dispatch(data, invoker, channel_id))


def help_response() -> dict:
    from .discord_commands import help_response as _help
    return _help()


def _with_link_button(resp: dict) -> dict:
    """An "Open on nbn.today" button under any public embed that links a page."""
    data = resp.get("data") or {}
    embeds = data.get("embeds") or []
    url = next((e.get("url") for e in embeds if e.get("url")), None)
    if url and not data.get("components") and not (data.get("flags", 0) & EPHEMERAL):
        data["components"] = [{"type": 1, "components": [
            {"type": 2, "style": 5, "label": "Open on nbn.today", "url": url}]}]
    return resp


# ── Slow commands and attachments ─────────────────────────────────────────────
# Discord drops an answer that takes over 3 seconds. A command gets
# INLINE_BUDGET to answer inline; past that the endpoint sends "thinking…"
# (a deferred response) and edits the answer in when it is ready, through the
# interaction's own webhook (valid 15 minutes, no bot token needed). An answer
# that turns out private (an error) can't replace a public "thinking…", so
# that one is deleted and the answer sent as a private follow-up instead.

INLINE_BUDGET = 2.2
DEFERRED_CHANNEL_MESSAGE = 5
AUTOCOMPLETE = 4
AUTOCOMPLETE_RESULT = 8
_DISCORD_API = "https://discord.com/api/v10"
_pending: set = set()   # keeps background follow-ups alive until they finish


def _multipart(payload: dict, files: list) -> tuple[bytes, str]:
    boundary = "nbnboundary" + os.urandom(8).hex()
    payload = dict(payload)
    payload["attachments"] = [{"id": i, "filename": f[0]} for i, f in enumerate(files)]
    out = io.BytesIO()

    def part(headers: str, body: bytes):
        out.write(f"--{boundary}\r\n{headers}\r\n\r\n".encode())
        out.write(body)
        out.write(b"\r\n")

    part('Content-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json',
         json.dumps(payload).encode())
    for i, (name, data, mime) in enumerate(files):
        part(f'Content-Disposition: form-data; name="files[{i}]"; filename="{name}"\r\n'
             f"Content-Type: {mime}", data)
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def _http_response(resp: dict) -> Response | dict:
    files = resp.pop("_files", None)
    if not files:
        return resp
    body, ctype = _multipart(resp, files)
    return Response(content=body, media_type=ctype)


async def _follow_up(task, app_id: str, token: str) -> None:
    import httpx
    base = f"{_DISCORD_API}/webhooks/{app_id}/{token}"
    try:
        resp = await task
    except Exception:
        logger.exception("discord command failed (deferred)")
        resp = _error("Something went wrong.")
    data = resp.get("data") or {}
    files = resp.pop("_files", None)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            if data.get("flags", 0) & EPHEMERAL:
                await client.delete(f"{base}/messages/@original")
                await client.post(base, json=data)
                return
            if files:
                body, ctype = _multipart(data, files)
                await client.patch(f"{base}/messages/@original", content=body,
                                   headers={"Content-Type": ctype})
            else:
                await client.patch(f"{base}/messages/@original", json=data)
    except Exception:
        logger.exception("discord follow-up failed")


async def _answer(payload: dict, invoker: dict):
    import asyncio
    from starlette.concurrency import run_in_threadpool
    task = asyncio.ensure_future(run_in_threadpool(
        dispatch, payload.get("data", {}), invoker, str(payload.get("channel_id") or "")))
    done, _ = await asyncio.wait({task}, timeout=INLINE_BUDGET)
    if done:
        return _http_response(task.result())
    job = asyncio.ensure_future(_follow_up(task, str(payload.get("application_id")),
                                           payload.get("token", "")))
    _pending.add(job)
    job.add_done_callback(_pending.discard)
    return {"type": DEFERRED_CHANNEL_MESSAGE}


@router.post("/api/discord/interactions")
async def interactions(request: Request):
    body = await request.body()
    sig  = request.headers.get("X-Signature-Ed25519", "")
    ts   = request.headers.get("X-Signature-Timestamp", "")
    if not _verify(body, sig, ts):
        return Response("invalid request signature", status_code=401)

    payload = await request.json()
    itype = payload.get("type")
    if itype == PING:
        return {"type": PONG}
    if itype == AUTOCOMPLETE:
        from .discord_commands import autocomplete
        try:
            invoker = (payload.get("member") or {}).get("user") or payload.get("user") or {}
            choices = autocomplete(payload.get("data", {}), invoker)
        except Exception:
            logger.exception("discord autocomplete failed")
            choices = []
        return {"type": AUTOCOMPLETE_RESULT, "data": {"choices": choices}}
    if itype == APPLICATION_COMMAND:
        # Guild commands carry the invoker under member.user; DMs under user.
        invoker = (payload.get("member") or {}).get("user") or payload.get("user") or {}
        try:
            return await _answer(payload, invoker)
        except Exception:
            logger.exception("discord command failed")
            return {"type": CHANNEL_MESSAGE,
                    "data": {"content": "Something went wrong.", "flags": EPHEMERAL}}
    if itype == MESSAGE_COMPONENT:
        # Front office channel buttons (routers/fo_buttons.py), "Who won?" on a
        # #transactions trade (routers/trade_votes.py), the tradeblock board's
        # team dropdowns (routers/tradeblock_board.py), else the TRC vote
        # buttons on trc-alerts posts (routers/trc_discord.py).
        from . import fo_buttons, trade_votes, tradeblock_board, trc_discord
        try:
            custom_id = str((payload.get("data") or {}).get("custom_id", ""))
            if custom_id.startswith("fo:"):
                return fo_buttons.handle(payload)
            if custom_id.startswith(trade_votes.PREFIX + ":"):
                return trade_votes.handle_component(payload)
            if custom_id.startswith(tradeblock_board.PREFIX + ":"):
                return tradeblock_board.handle_component(payload)
            return trc_discord.handle_component(payload)
        except Exception:
            logger.exception("discord component failed")
            return {"type": CHANNEL_MESSAGE,
                    "data": {"content": "Something went wrong.", "flags": EPHEMERAL}}
    return {"type": CHANNEL_MESSAGE,
            "data": {"content": "Unsupported interaction.", "flags": EPHEMERAL}}
