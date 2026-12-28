"""Slash commands added in the December 2026 refresh: league news (tonight's
slate, results, playoff odds, injuries, the award race, power rankings),
player pages (game log, single-game highs, contract), team pages (picks,
trading block, recent moves, the franchise share price chart) and member
profiles.

Each command reads the same module the site's page reads, so the bot can't
tell a different story from the page it links to: `tonight.tonight()` for
/tonight, `results_post.build_payload` for /scores, `award_race.current` for
/race, the published `final` table for /power-rankings, `get_team_picks` for
/team picks, `_describe` for /team moves, and the fair-value history for
/team shares. Nothing here writes.

A handler returns the interaction response dict that `routers/discord.py`
returns to Discord. `_files` on the response is not Discord's: the endpoint
pops it and sends the reply as multipart with those files attached (the share
price chart).
"""
from __future__ import annotations

import io
from datetime import date as _date

from .constants import TEAM_NAMES, DERIVED_DIR
from .storage import _current_league_year, _parse_dollar
from .players import _display_name, player_bios_shared
from . import discord as d

SITE = "https://nbn.today"
OWNER_STATS_CSV = DERIVED_DIR / "data" / "owner_stats.csv"


_slug_teams: dict = {"at": 0.0, "map": {}}


def slug_teams() -> dict[str, str]:
    """slug -> current team, from the 30 roster files. Autocomplete asks on
    every keystroke, so the map is kept for a minute."""
    import time
    from .roster_picks import get_roster_slugs
    if time.time() - _slug_teams["at"] > 60:
        _slug_teams["map"] = {s: t for t, slugs in get_roster_slugs().items() for s in slugs}
        _slug_teams["at"] = time.time()
    return _slug_teams["map"]


def _color(team: str | None) -> int:
    return d.TEAM_COLORS.get(team or "", d.NBN_BLUE)


def _reply(embed: dict, ephemeral: bool = False) -> dict:
    data = {"embeds": [embed]}
    if ephemeral:
        data["flags"] = d.EPHEMERAL
    return {"type": d.CHANNEL_MESSAGE, "data": data}


def _code(cols, rows) -> str:
    return "```\n" + d._grid(cols, rows) + "\n```"


def _pct(p) -> str:
    if p is None:
        return "–"
    if p >= 0.995 and p < 1:
        return ">99%"
    if 0 < p < 0.005:
        return "<1%"
    return f"{round(p * 100)}%"


def _bio_name(slug: str, bios: dict | None = None) -> str:
    bios = player_bios_shared() if bios is None else bios
    return _display_name((bios.get(slug) or {}).get("name") or slug)


def _resolve(query: str, usage: str):
    """A player from the stats universe, else from the bios (a rookie with no
    games yet). Returns (slug, name) or an error response."""
    got = d.resolve_player(query, usage=usage)
    if isinstance(got, tuple):
        return got
    bios = player_bios_shared()
    universe = {s: _display_name(b.get("name") or s) for s, b in bios.items()}
    alt = d.resolve_player(query, universe, usage=usage)
    if isinstance(alt, tuple):
        return alt
    return d._error(got["error"])


# ── /tonight ─────────────────────────────────────────────────────────────────

def _game_line(g: dict) -> str:
    a, h = g["away"], g["home"]
    rec = g.get("records") or {}
    head = f"**{a}** ({rec.get('away', '')}) @ **{h}** ({rec.get('home', '')})"
    bits = [g.get("time_et") and f"{g['time_et']} ET"]
    line = g.get("line") or {}
    if line.get("fav") and line.get("spread"):
        bits.append(f"{line['fav']} −{line['spread']:g}")
    if g.get("cup"):
        bits.append("🏆 NBA Cup")
    out = head + "\n" + " · ".join(b for b in bits if b)
    if g.get("stream"):
        who = g.get("streamer") or "streamer TBD"
        link = f" · [Watch]({g['youtube_url']})" if g.get("youtube_url") else ""
        out += f"\n📺 Streamed · {who}{link}"
    stories = g.get("storylines") or []
    if stories:
        first = stories[0]
        out += f"\n*{first if isinstance(first, str) else first.get('text', '')}*"
    return out


def tonight_response() -> dict:
    from . import tonight
    t = tonight.tonight()
    day = t["date"]
    nice = _date.fromisoformat(day).strftime("%a %b %-d")
    if not t["games"]:
        nxt = t.get("next") or {}
        msg = "No games today."
        if nxt.get("date"):
            msg += f" Next slate: **{_date.fromisoformat(nxt['date']).strftime('%a %b %-d')}**"
            if nxt.get("count"):
                msg += f" ({nxt['count']} games)"
            msg += "."
        return _reply({"title": f"🏀 Tonight — {nice}", "url": f"{SITE}/", "color": d.NBN_BLUE,
                       "description": msg})
    games = sorted(t["games"], key=tonight._time_key)
    desc = "\n\n".join(_game_line(g) for g in games)
    title = f"🏀 Tonight — {nice} · {t['count']} game{'s' if t['count'] != 1 else ''}"
    if t.get("holiday"):
        title += f" · {t['holiday'].get('name', '') if isinstance(t['holiday'], dict) else t['holiday']}"
    feat = next((g for g in games if g.get("featured")), games[0])
    return _reply({"title": title, "url": f"{SITE}/", "color": _color(feat["home"]),
                   "description": desc[:4090],
                   "footer": {"text": "Lines from the playoff-odds model · nbn.today"}})


# ── /scores ──────────────────────────────────────────────────────────────────

def _latest_result_date(season: str) -> str | None:
    from .game_highs import get_index
    index = get_index()[0]
    sid = index.strings.ids.get(season)
    if sid is None:
        return None
    vals, dates, seasons = index.strings.values, index.meta["date"], index.meta["season"]
    best = max((dates[i] for i in range(index.n) if seasons[i] == sid),
               key=lambda x: vals[x], default=None)
    return vals[best] if best is not None else None


def scores_response(date_arg: str) -> dict:
    from .boxscores import get_boxscores
    from .results_post import build_payload
    season = _current_league_year()
    day = (date_arg or "").strip()
    if day:
        try:
            _date.fromisoformat(day)
        except ValueError:
            return d._error("Dates look like `2026-12-27`.")
    else:
        day = _latest_result_date(season)
        if not day:
            return d._error("No results this season yet.")
    games = get_boxscores(date=day, season=season)
    games = games.get("games", games) if isinstance(games, dict) else games
    if not games:
        return d._error(f"No box scores entered for **{day}**.")
    payload = build_payload(day, season, games, more=False)
    embed = payload["embeds"][0]
    embed.pop("timestamp", None)
    return _reply(embed)


# ── /player log, /player highs, /player contract ─────────────────────────────

def log_response(player_arg: str, games_arg: str) -> dict:
    from .boxscores import get_player_gamelog
    got = _resolve(player_arg, "/player log player:<name>")
    if isinstance(got, dict):
        return got
    slug, name = got
    try:
        n = max(1, min(int(games_arg or 10), 20))
    except ValueError:
        n = 10
    rows = get_player_gamelog(slug)[:n]
    if not rows:
        return d._error(f"No games on record for **{name}**.")
    data = []
    for r in rows:
        opp = ("vs " if r["home"] else "@ ") + r["opp_raw"]
        res = f"{r['wl']} {r['team_pts']}-{r['opp_pts']}" if r["wl"] else ""
        fg = f"{r.get('fgm', 0)}/{r.get('fga', 0)}"
        data.append([r["date"][5:], opp, res, str(r["min"]), str(r["pts"]), str(r["reb"]),
                     str(r["ast"]), fg])
    table = _code([("DATE", True), ("OPP", True), ("RESULT", True), ("MIN", False),
                   ("PTS", False), ("REB", False), ("AST", False), ("FG", False)], data)
    team = rows[0]["team"]
    return _reply({"title": f"{name} — last {len(rows)} games", "color": _color(team),
                   "url": f"{SITE}/players/?p={slug}", "description": table})


HIGH_CATS = {"P": "Points", "R": "Rebounds", "A": "Assists", "S": "Steals", "B": "Blocks",
             "3PM": "Threes made", "PRA": "Pts + Reb + Ast", "STK": "Stocks (Stl + Blk)",
             "GMSC": "Game Score"}
HIGH_COL = {"P": "P", "R": "R", "A": "A", "S": "S", "B": "B", "3PM": "3PM", "GMSC": "GMSC"}


def highs_response(stat_arg: str, player_arg: str, team: str, season_arg: str,
                   playoffs: bool) -> dict:
    from .game_highs import get_index
    stat = (stat_arg or "P").upper()
    if stat not in HIGH_CATS:
        stat = "P"
    slugs, who = None, ""
    if player_arg:
        got = _resolve(player_arg, "/highs player:<name>")
        if isinstance(got, dict):
            return got
        slugs, who = {got[0]}, got[1]
    season = d._norm_season(season_arg) if season_arg and season_arg != "all" else ""
    index = get_index()[0]
    ok = index.filter(gametype="PLAYOFF" if playoffs else "REGULAR", season=season, team=team,
                      slugs=slugs)
    rows = index.top_games(stat, ok, 10)
    if not rows:
        return d._error("No games match those filters.")
    data = []
    for r in rows:
        val = r["value"]
        val = f"{val:.1f}" if isinstance(val, float) else str(val)
        opp = ("vs " if r["home"] else "@ ") + r["opp"]
        y, m, dd = r["date"].split("-")
        data.append([f"{r['rank']}.", d._short_name(r["player"]), r["team"], opp,
                     f"{int(m)}/{int(dd)}/{y[2:]}", val])
    abbr = {"P": "PTS", "R": "REB", "A": "AST", "S": "STL", "B": "BLK", "GMSC": "GMSC"}.get(stat, stat)
    table = _code([("#", True), ("PLAYER", True), ("TM", True), ("OPP", True),
                   ("DATE", True), (abbr, False)], data)
    scope = " · ".join(x for x in (who, TEAM_NAMES.get(team, ""), season or "All-time",
                                   "Playoffs" if playoffs else "") if x)
    return _reply({"title": f"Single-game highs — {HIGH_CATS[stat]}", "color": _color(team),
                   "url": f"{SITE}/stats/highs/", "description": f"{scope}\n{table}"})


def contract_response(player_arg: str) -> dict:
    got = _resolve(player_arg, "/player contract player:<name>")
    if isinstance(got, dict):
        return got
    slug, name = got
    bio = player_bios_shared().get(slug) or {}
    cur = _current_league_year()
    salaries = bio.get("salaries") or {}
    holds = bio.get("cap_holds") or {}
    seasons = sorted((s for s in salaries if s >= cur), key=d._season_sort_key)
    team = slug_teams().get(slug, "")
    if not seasons:
        return _reply({"title": f"{name} — contract", "color": _color(team),
                       "url": f"{SITE}/players/contract/?p={slug}",
                       "description": "No contract on the books from this season on."})
    rows, note = [], ""
    for s in seasons:
        tag = holds.get(s) or ""
        amount = _parse_dollar(salaries.get(s))
        if tag in ("UFA", "RFA"):
            rows.append([s, f"${amount / 1e6:.1f}M", f"{tag} hold"])
            note = "A UFA/RFA line is the free-agent hold after the deal ends, not a contract year."
            break
        label = {"PLAYER_OPT": "player option", "TEAM_OPT": "team option",
                 "NON_GTD": "non-guaranteed"}.get(tag, "")
        rows.append([s, f"${amount / 1e6:.1f}M", label])
    desc = _code([("SEASON", True), ("SALARY", False), ("", True)], rows)
    if bio.get("type") == "two-way":
        desc = "Two-way contract\n" + desc
    if note:
        desc += f"\n*{note}*"
    return _reply({"title": f"{name} — contract", "color": _color(team),
                   "url": f"{SITE}/players/contract/?p={slug}", "description": desc})


# ── /odds ────────────────────────────────────────────────────────────────────

def odds_response(team: str) -> dict:
    from .playoff_odds import get_playoff_odds
    try:
        run = get_playoff_odds()
    except Exception:
        return d._error("No playoff odds have been computed yet.")
    teams = {t["team"]: t for t in run["teams"]}
    url = f"{SITE}/standings/"
    foot = {"text": f"{run['sims']:,} simulations · {run['date']}"}
    if team:
        t = teams.get(team)
        if not t:
            return d._error(f"No odds for **{team}**.")
        prev = run.get("prev", {}).get(team)
        move = ""
        if prev is not None:
            delta = round((t["playoffs"] - prev) * 100)
            move = (f"\nPlayoff odds {'up' if delta > 0 else 'down'} {abs(delta)} points since "
                    f"{_date.fromisoformat(run['prev_date']).strftime('%b %-d')}") if delta else ""
        seed = max(t.get("seeds", {}).items(), key=lambda kv: kv[1], default=(None, 0))
        rows = [["Make playoffs", _pct(t["playoffs"])],
                ["Top 6 (no play-in)", _pct(t["top6"])],
                ["Play-in", _pct(t["play_in"])],
                ["Win a round", _pct(t["second_round"])],
                ["Conf finals", _pct(t["conf_finals"])],
                ["Finals", _pct(t["finals"])],
                ["Title", _pct(t["title"])]]
        desc = (f"**{t['w']}–{t['l']}**, projected **{t['proj_w']:.0f}–{t['games'] - round(t['proj_w'])}**"
                + (f" · most likely the {seed[0]} seed ({_pct(seed[1])})" if seed[0] else "") + move
                + "\n```\n" + d._kv_table([(k, v) for k, v in rows]) + "\n```")
        return _reply({"title": f"{TEAM_NAMES[team]} — playoff odds", "color": _color(team),
                       "url": url, "description": desc, "footer": foot})
    parts = []
    for conf in ("East", "West"):
        ts = sorted((t for t in run["teams"] if t["conf"] == conf), key=lambda t: -t["proj_w"])
        rows = [[t["team"], f"{t['w']}-{t['l']}", f"{t['proj_w']:.0f}", _pct(t["playoffs"]),
                 _pct(t["title"])] for t in ts]
        parts.append(f"**{conf}**\n" + _code([("TM", True), ("W-L", False), ("PROJ", False),
                                              ("PO", False), ("TITLE", False)], rows))
    return _reply({"title": "Playoff odds", "color": d.NBN_BLUE, "url": url,
                   "description": "\n".join(parts), "footer": foot})


# ── /injuries ────────────────────────────────────────────────────────────────

def injuries_response(team: str) -> dict:
    from .injuries import load_injuries
    inj = load_injuries()
    bios = player_bios_shared()
    players = [p for p in (inj.get("players") or {}).values() if not team or p.get("team") == team]
    last = (inj.get("last_report") or {}).get("date", "")
    if not players:
        where = f" on **{TEAM_NAMES[team]}**" if team else ""
        return _reply({"title": "🚑 Injury report", "color": _color(team), "url": f"{SITE}/injuries/",
                       "description": f"Nobody is injured{where}.",
                       "footer": {"text": f"Report of {last}" if last else "nbn.today/injuries"}})
    by_team: dict[str, list[dict]] = {}
    for p in players:
        by_team.setdefault(p.get("team") or "FA", []).append(p)
    blocks = []
    for tm in sorted(by_team):
        lines = []
        for p in sorted(by_team[tm], key=lambda p: -(p.get("ovr") or 0)):
            dur = f" · {p['duration']}" if p.get("duration") else ""
            lines.append(f"{_bio_name(p['slug'], bios)} — {p.get('status', 'Out')}, "
                         f"{p.get('injury', '')}{dur}")
        blocks.append(f"**{tm}**\n" + "\n".join(lines))
    desc = "\n\n".join(blocks)
    if len(desc) > 4090:
        desc = desc[:4080] + "\n…"
    return _reply({"title": "🚑 Injury report" + (f" — {TEAM_NAMES[team]}" if team else ""),
                   "color": _color(team), "url": f"{SITE}/injuries/", "description": desc,
                   "footer": {"text": f"Report of {last}" if last else "nbn.today/injuries"}})


# ── /race ────────────────────────────────────────────────────────────────────

AWARDS = {"MVP": "MVP", "DPOY": "Defensive Player", "ROTY": "Rookie of the Year",
          "6MOY": "Sixth Man", "MIP": "Most Improved"}


def race_response(award_arg: str) -> dict:
    from . import award_race
    key = (award_arg or "MVP").upper()
    if key not in AWARDS:
        key = "MVP"
    season = _current_league_year()
    rows = award_race.current(key, season)[:10]
    if not rows:
        return d._error(f"No {AWARDS[key]} race yet this season.")
    data = []
    for i, r in enumerate(rows, 1):
        g = r.get("G") or 1
        line = f"{r['PTS'] / g:.1f}/{r['REB'] / g:.1f}/{r['AST'] / g:.1f}"
        if key == "DPOY":
            line = f"{r['STL'] / g:.1f}s {r['BLK'] / g:.1f}b"
        data.append([f"{i}.", d._short_name(r["name"]), r.get("team", ""), line])
    head = "STL/BLK" if key == "DPOY" else "P/R/A"
    table = _code([("#", True), ("PLAYER", True), ("TM", True), (head, False)], data)
    return _reply({"title": f"{AWARDS[key]} race — {season}", "color": _color(rows[0].get("team")),
                   "url": f"{SITE}/awards/race/", "description": table,
                   "footer": {"text": "Ranked by the /awards/race formula"}})


# ── /power-rankings ──────────────────────────────────────────────────────────

def rankings_response() -> dict:
    from .news import load_articles
    from .news_rankings import is_ranking
    pubs = [a for a in load_articles()
            if is_ranking(a) and a.get("status") == "published" and a.get("final")]
    if not pubs:
        return d._error("No power rankings have been published yet.")
    a = max(pubs, key=lambda a: a.get("published_at") or "")
    data = []
    for r in a["final"]:
        mv = r.get("move")
        arrow = "" if mv is None else ("–" if mv == 0 else (f"▲{mv}" if mv > 0 else f"▼{-mv}"))
        rank = f"T-{r['rank']}" if r.get("tied") else str(r["rank"])
        data.append([rank, r["team"], arrow, f"{r['avg']:.2f}"])
    table = _code([("#", True), ("TM", True), ("MOVE", True), ("AVG", False)], data)
    voters = len(a.get("voters") or [])
    return _reply({"title": a.get("title") or "Power Rankings", "color": _color(a["final"][0]["team"]),
                   "url": f"{SITE}/news/view/?id={a['id']}", "description": table,
                   "footer": {"text": f"Consensus of {voters} ballots · published "
                                      f"{(a.get('published_at') or '')[:10]}"}})


# ── /team picks, /team block, /team moves ────────────────────────────────────

_ROUND = {1: "1st", 2: "2nd", "1": "1st", "2": "2nd"}


def picks_response(team: str) -> dict:
    from .roster_picks import get_team_picks
    picks = [p for p in get_team_picks(team, claims="all") if not p.get("player")]
    if not picks:
        return d._error(f"**{TEAM_NAMES[team]}** holds no future picks.")
    lines = []
    for p in sorted(picks, key=lambda p: (p["year"], int(p["round"]), p["orig"])):
        head = f"**{p['year']} {_ROUND.get(p['round'], p['round'])}**"
        head += " (own)" if p["orig"] == team else f" via {p['orig']}"
        leaves = [lf for lf in (p.get("leaves") or []) if lf.get("team") == team]
        terms = [lf["description"] for lf in leaves]
        if not leaves:
            if p.get("owner") and p["owner"] != team:
                terms.append(f"owner {p['owner']}")
            if p.get("protected"):
                terms.append(f"top-{p['protected']} protected")
            if p.get("swap_owner"):
                terms.append(f"{p['swap_owner']} can swap")
            if p.get("notes"):
                terms.append(p["notes"])
        if terms:
            head += " — " + "; ".join(terms)
        if p.get("frozen"):
            head += " 🔒"
        lines.append(head)
    return _reply({"title": f"{TEAM_NAMES[team]} — draft picks", "color": _color(team),
                   "url": f"{SITE}/teams/{team}/", "description": "\n".join(lines)[:4090],
                   "footer": {"text": "Includes every pick the team holds any part of"}})


_MOTIVE = {"buying": "Buying", "retooling": "Retooling", "selling": "Selling",
           "take_on": "can take on salary", "shed": "looking to shed salary"}


def block_response(team: str) -> dict:
    from .roster_picks import get_trading_block
    blk = get_trading_block().get(team) or {}
    out = []
    mot = blk.get("motive") or {}
    if mot:
        bits = [_MOTIVE.get(mot.get("direction"), ""), _MOTIVE.get(mot.get("salary"), "")]
        if mot.get("wants_positions"):
            bits.append("wants " + "/".join(mot["wants_positions"]))
        if mot.get("wants_assets"):
            bits.append("wants " + ", ".join(x.replace("_", " ") for x in mot["wants_assets"]))
        line = " · ".join(b for b in bits if b)
        if mot.get("note"):
            line += f"\n*{mot['note']}*"
        if line:
            out.append(line)
    players = blk.get("players") or []
    if players:
        rows = []
        for p in players:
            stance = "🔥 shopping" if p.get("stance") == "shopping" else "listening"
            note = f" — {p['notes']}" if p.get("notes") else ""
            rows.append(f"{p['player']} · {stance}{note}")
        out.append("**Players**\n" + "\n".join(rows))
    picks = blk.get("picks") or []
    if picks:
        rows = [f"{p['year']} {p['round']} ({p.get('team', team)})"
                + (" · 🔥 shopping" if p.get("stance") == "shopping" else "")
                + (f" — {p['notes']}" if p.get("notes") else "") for p in picks]
        out.append("**Picks**\n" + "\n".join(rows))
    if not players and not picks:
        out.append("Nothing listed.")
    return _reply({"title": f"{TEAM_NAMES[team]} — trading block", "color": _color(team),
                   "url": f"{SITE}/trade/", "description": "\n\n".join(out)[:4090]})


def _trade_line(desc: str) -> str:
    """`_describe`'s trade block ("**BOS** receives:", then one "← Kyrie
    Irving (from UTA)" line per asset) as one line: "BOS get Kyrie Irving,
    Hansen Yang · UTA get …". In a two-team deal the sender is implied, so
    "(from …)" is kept only when more teams are in it."""
    import re
    groups: list[tuple[str, list[str]]] = []
    for raw in desc.splitlines():
        line = raw.replace("\u3000", "").replace("**", "").strip()
        m = re.match(r"^([A-Z]{3}) receives:?$", line)
        if m:
            groups.append((m.group(1), []))
        elif line.startswith("←") and groups:
            groups[-1][1].append(line.lstrip("← ").strip())
    if not groups:
        return desc
    if len(groups) == 2:
        groups = [(tm, [re.sub(r" \(from [A-Z]{3}\)$", "", a) for a in assets]) for tm, assets in groups]
    return " · ".join(f"{tm} get {', '.join(assets) or 'nothing'}" for tm, assets in groups)


def moves_response(team: str) -> dict:
    from .transactions import list_transactions
    from .discord_notify import TYPE_LABELS, _describe, _teams
    txns = list_transactions(team=team or None, limit=10)
    txns = txns.get("transactions", txns) if isinstance(txns, dict) else txns
    if not txns:
        return d._error("No transactions on record.")
    bios = player_bios_shared()
    blocks = []
    for t in txns[:10]:
        det = t.get("details") or {}
        kind = TYPE_LABELS.get(t.get("type"), t.get("type", ""))
        teams = " · ".join(_teams(t))
        who = f" {_bio_name(det['player'], bios)}" if det.get("player") and t.get("type") != "trade" else ""
        body = _describe(t, bios)
        if t.get("type") == "trade":
            body = _trade_line(body)
        body = body.replace("　", "").replace("\n", " ").replace("**", "")
        when = _date.fromisoformat(t["date"][:10]).strftime("%b %-d") if t.get("date") else ""
        lead = f"**{teams}** " if teams else ""
        blocks.append(f"`{when}` {lead}{kind}{who}\n{body[:300]}")
    title = f"{TEAM_NAMES[team]} — recent moves" if team else "Recent moves"
    url = f"{SITE}/transactions/" + (f"?team={team}" if team else "")
    return _reply({"title": title, "color": _color(team), "url": url,
                   "description": "\n\n".join(blocks)[:4090]})


# ── /team shares: the franchise share price chart ────────────────────────────

SHARE_RANGES = {"season": "this season", "30": "last 30 days", "all": "all-time"}


def shares_response(team: str, range_arg: str) -> dict:
    from .fair_value import read_history
    from .tweet_charts import draw, _short_date
    rng = range_arg if range_arg in SHARE_RANGES else "season"
    rows = [r for r in read_history() if team in (r.get("teams") or {})]
    rows.sort(key=lambda r: r["date"])
    if not rows:
        return d._error(f"No share price history for **{team}** yet.")
    if rng == "season":
        rows = [r for r in rows if r.get("season") == rows[-1].get("season")]
    elif rng == "30":
        rows = rows[-30:]
    if len(rows) < 2:
        return d._error("Not enough price history to chart yet.")

    def price(r):
        x = r["teams"][team]
        return round(x.get("market") or x["price"], 2)

    pts = [{"label": _short_date(r["date"]), "value": price(r), "hi": False} for r in rows]
    pts[-1]["hi"] = True
    first, last = pts[0]["value"], pts[-1]["value"]
    chg = (last / first - 1) * 100 if first else 0
    hi = max(pts, key=lambda p: p["value"])
    lo = min(pts, key=lambda p: p["value"])
    img = draw({"form": "time", "shape": "line", "title": TEAM_NAMES[team], "team": team,
                "subtitle": f"Share price (NB¥), {SHARE_RANGES[rng]}", "points": pts, "decimals": 2})
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG", optimize=True)
    sign = "+" if chg >= 0 else ""
    desc = (f"**¥{last:,.2f}** · {sign}{chg:.1f}% {SHARE_RANGES[rng]}\n"
            f"High ¥{hi['value']:,.2f} ({hi['label']}) · Low ¥{lo['value']:,.2f} ({lo['label']})")
    embed = {"title": f"{TEAM_NAMES[team]} — share price", "color": _color(team),
             "url": f"{SITE}/finances/", "description": desc,
             "image": {"url": "attachment://shares.png"},
             "footer": {"text": "Fair value plus market mood, as on /finances"}}
    resp = _reply(embed)
    resp["_files"] = [("shares.png", buf.getvalue(), "image/png")]
    return resp


# ── /profile and the "NBN profile" user command ──────────────────────────────

def _team_of(member: dict) -> str | None:
    for r in member.get("roles") or []:
        if r.upper() in TEAM_NAMES:
            return r.upper()
    return None


def profile_response(member_name: str | None) -> dict:
    from .auth import load_members
    if not member_name:
        return d._error("That Discord user isn't linked to an NBN member yet.")
    m = load_members().get(member_name) or {}
    team = _team_of(m)
    row = next((r for r in d._load_csv(OWNER_STATS_CSV)
                if (r.get("owner") or "").lower() == member_name.lower()), None)
    lines = []
    if team:
        lines.append(f"**{TEAM_NAMES[team]}**")
    if row:
        rings = int(float(row.get("championships") or 0))
        lines.append(f"{row['seasons']} seasons · {row.get('teams', '').replace(',', ', ')}")
        pct = f"{float(row['reg_pct']):.3f}".lstrip("0")
        lines.append(f"Regular season **{row['reg_w']}–{row['reg_l']}** ({pct})")
        lines.append(f"Playoffs **{row['playoff_w']}–{row['playoff_l']}** · "
                     f"{row['playoff_appearances']} trips · {row['po_finals']} Finals"
                     + (f" · {'🏆' * rings}" if rings else ""))
        if row.get("best_reg_season"):
            lines.append(f"Best record {row['best_reg_season']}")
    else:
        lines.append("No GM record yet.")
    tenures = m.get("tenures") or []
    if len(tenures) > 1:
        lines.append("\n" + " → ".join(f"{t.get('team', '').upper()} ({(t.get('start') or '')[:4]})"
                                       for t in tenures))
    return _reply({"title": member_name, "color": _color(team), "url": f"{SITE}/owners/",
                   "description": "\n".join(lines)})
