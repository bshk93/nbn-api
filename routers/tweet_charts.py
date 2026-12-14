"""Generic charts for NBN Twitter: a shape plus a named data series.

The box score run names a chart in one line,

    {"kind": "chart", "shape": "columns", "series": "player.games",
     "slug": "barnes-scottie", "stat": "PTS", "last": 10}

and the API reads every number from its own data and draws it. As with the
ticker and stat line cards (tweet_images.py), nothing on the picture comes
from the tweet, so a chart can't show a number the data doesn't, and the
writer spends one line on it rather than a table of values.

A series resolves to one of four forms, and each form allows its shapes:

    time     points over games, days or seasons   line, columns
    rank     a ranked list                         hbar
    parts    shares of one whole                   donut
    compare  two sides, stat by stat               compare

SERIES below lists every series, its arguments and the shapes it allows; the
skill's table (parse-boxscores.md step 8) is written from it. `check` runs the
same resolution without drawing, for build/check_tweets.py
(`POST /api/tweets/charts/check`).

Style (the dataviz rules, on the cards' dark ground): one series per chart and
no legend for it, the title names it; 2px lines, thin bars with rounded ends
and a gap between them; a recessive grid; labels on the highlighted mark only
or on every bar when there are few; text in ink, never the series colour. The
donut takes the categorical slots in fixed order (validated adjacent pairs on
the dark surface), with anything past five folded into a grey "Rest", and
every slice labelled.
"""
from __future__ import annotations

import csv
import math
from typing import Optional

from PIL import Image, ImageDraw

from stats_build.pipeline import counts

from .constants import DATA_DIR, DERIVED_DIR, TEAM_NAMES

CARD_W, CARD_H = 1200, 675
INK = (13, 17, 28)
MUTED = (150, 158, 175)
SOFT = (205, 210, 222)
GRID = (36, 41, 54)
BAR_DIM = (70, 78, 96)
UP = (52, 199, 89)
DOWN = (255, 69, 58)
REST = (96, 102, 116)
# Categorical slots 1-5, dark-surface steps, in fixed order.
SLOTS = [(0x39, 0x87, 0xe5), (0xd9, 0x59, 0x26), (0x19, 0x9e, 0x70),
         (0xc9, 0x85, 0x00), (0xd5, 0x51, 0x81)]

FORMS = {"time": ("line", "columns"), "rank": ("hbar",), "parts": ("donut",), "compare": ("compare",)}

# Box score stats a chart can show: label, gamelog / box line key, player_seasons column.
STATS = {
    "PTS": ("points", "pts", "PTS"), "REB": ("rebounds", "reb", "REB"),
    "AST": ("assists", "ast", "AST"), "STL": ("steals", "stl", "STL"),
    "BLK": ("blocks", "blk", "BLK"), "3PM": ("threes", "tpm", "3PM"),
    "MIN": ("minutes", "min", "MIN"), "TOV": ("turnovers", "tov", "TOV"),
}
LEADER_STATS = ("PTS", "REB", "AST", "STL", "BLK", "3PM")
TEAM_STATS = {"margin": "point margin", "pts": "points scored", "opp_pts": "points allowed",
              "record": "games over .500"}

SERIES = {
    "player.games":   ("time", "slug, stat, last (3-30, default 10): one stat game by game this season"),
    "player.seasons": ("time", "slug, stat: per-game average each season of his career"),
    "team.games":     ("time", "team, stat (margin|pts|opp_pts|record), last (3-30): game by game this season"),
    "team.price":     ("time", "team, last (5-60 days): fair-value share price"),
    "leaders":        ("rank", "stat (PTS|REB|AST|STL|BLK|3PM), n (3-10): per-game league leaders"),
    "award.race":     ("rank", "award (MVP|DPOY|ROTY|6MOY|MIP), n (3-10): the /awards/race ladder"),
    "player.scoring": ("parts", "slug, in the tweet's game: points from 2s, 3s and free throws"),
    "team.scoring":   ("parts", "team, in the tweet's game: each player's share of the points"),
    "players.compare": ("compare", "slugs [a, b], scope game|season: two players side by side"),
    "game.teams":     ("compare", "the tweet's game: the two teams' totals side by side"),
}


class ChartError(ValueError):
    pass


# ── Data ─────────────────────────────────────────────────────────────────────

def _season() -> str:
    from .storage import _current_league_year
    return _current_league_year()


def _bio(slug: str) -> dict:
    from .players import player_bios_shared
    bio = player_bios_shared().get(slug or "")
    if not bio:
        raise ChartError(f"no player {slug!r}")
    return bio


def _name(raw: str) -> str:
    from .tonight import display_name
    return display_name(raw or "")


def _short(raw: str) -> str:
    """Last name, as a chart label: "Barnes". Two-word surnames stay whole."""
    n = _name(raw)
    parts = n.split(" ", 1)
    return parts[1] if len(parts) == 2 else n


def _stat(spec) -> str:
    s = (spec.stat or "PTS").upper()
    if s not in STATS:
        raise ChartError(f"stat {spec.stat!r}: one of {', '.join(STATS)}")
    return s


def _game(ctx: dict) -> dict:
    teams = ctx["teams"]
    if len(teams) != 2:
        raise ChartError("this series is about the tweet's game: set `teams`")
    for g in ctx["games"]():
        if {g["home_team"], g["away_team"]} == set(teams):
            return g
    raise ChartError(f"no game {teams[0]} @ {teams[1]} on {ctx['date']}")


def _line_in(g: dict, slug: str):
    for side in ("home", "away"):
        for p in g.get(f"{side}_players") or []:
            if p.get("slug") == slug:
                return g[f"{side}_team"], p
    return None, None


def _games_cap(spec):
    if spec.last > 30:
        raise ChartError("a game-by-game chart shows at most 30 games (`last`)")


def _player_games(spec, ctx) -> dict:
    stat = _stat(spec)
    bio = _bio(spec.slug)
    _games_cap(spec)
    from .boxscores import get_player_gamelog
    season = _season()
    rows = [r for r in get_player_gamelog(spec.slug) if r["season"] == season and r["date"] <= ctx["date"]]
    rows.sort(key=lambda r: r["date"])
    rows = rows[-spec.last:]
    if len(rows) < 3:
        raise ChartError(f"{spec.slug} has {len(rows)} games this season; a chart needs 3")
    key = STATS[stat][1]
    team = rows[-1]["team"]
    pts = [{"label": r["opp_raw"], "value": r[key], "hi": r["date"] == ctx["date"]} for r in rows]
    if not any(p["hi"] for p in pts):
        pts[-1]["hi"] = True
    return {"form": "time", "title": _name(bio.get("name")), "team": team, "slug": spec.slug,
            "subtitle": f"{STATS[stat][0].capitalize()}, last {len(rows)} games",
            "points": pts, "decimals": 0}


def _player_seasons(spec, ctx) -> dict:
    stat = _stat(spec)
    bio = _bio(spec.slug)
    col = STATS[stat][2]
    by: dict = {}
    team = ""
    with (DERIVED_DIR / "players" / "player_seasons.csv").open(newline="") as fh:
        for r in csv.DictReader(fh):
            if r.get("SLUG") != spec.slug or r.get("SEASON") in (None, "", "NA"):
                continue
            try:
                g, v = float(r.get("G") or 0), float(r.get(col) or 0)
            except ValueError:
                continue
            s = by.setdefault(r["SEASON"], [0.0, 0.0])
            s[0] += g
            s[1] += v
            team = r.get("TEAM") or team
    seasons = sorted(s for s, (g, _) in by.items() if g > 0)
    if len(seasons) < 2:
        raise ChartError(f"{spec.slug} has {len(seasons)} NBN season(s); a career chart needs 2")
    now = _season()
    pts = [{"label": s, "value": by[s][1] / by[s][0], "hi": s == now} for s in seasons]
    if not any(p["hi"] for p in pts):
        pts[-1]["hi"] = True
    return {"form": "time", "title": _name(bio.get("name")), "team": team, "slug": spec.slug,
            "subtitle": f"{STATS[stat][0].capitalize()} per game, by season", "points": pts, "decimals": 1}


def _team_games(spec, ctx) -> dict:
    team = spec.team
    if not team:
        raise ChartError("team.games needs `team`")
    _games_cap(spec)
    stat = (spec.stat or "margin").lower()
    if stat not in TEAM_STATS:
        raise ChartError(f"team.games stat {spec.stat!r}: one of {', '.join(TEAM_STATS)}")
    games: dict = {}
    path = DATA_DIR / f"allstats-{_season()}.csv"
    if path.exists():
        with path.open(newline="") as fh:
            for r in csv.DictReader(fh):
                if (r.get("TEAM", "").strip() == team and r.get("DATE", "") <= ctx["date"]
                        and counts(r)):
                    games.setdefault(r["DATE"], r)
    dates = sorted(games)
    if len(dates) < 3:
        raise ChartError(f"{team} has {len(dates)} games this season; a chart needs 3")
    over, rows = 0, []
    for d in dates:
        r = games[d]
        us, them = int(r.get("TEAM_PTS") or 0), int(r.get("OPP_TEAM_PTS") or 0)
        over += 1 if us > them else -1
        rows.append((d, (r.get("OPP_RAW") or r.get("OPP") or "").lstrip("@"), us, them, over))
    rows = rows[-spec.last:]
    val = {"margin": lambda x: x[2] - x[3], "pts": lambda x: x[2], "opp_pts": lambda x: x[3],
           "record": lambda x: x[4]}[stat]
    pts = [{"label": x[1], "value": val(x), "hi": x[0] == ctx["date"]} for x in rows]
    if not any(p["hi"] for p in pts):
        pts[-1]["hi"] = True
    return {"form": "time", "title": TEAM_NAMES.get(team, team), "team": team,
            "subtitle": f"{TEAM_STATS[stat].capitalize()}, last {len(rows)} games", "points": pts,
            "decimals": 0, "signed": stat in ("margin", "record"), "polar": stat == "margin"}


def _team_price(spec, ctx) -> dict:
    team = spec.team
    if not team:
        raise ChartError("team.price needs `team`")
    hist = ctx["history"]()
    rows = sorted((r for r in hist if r["date"] <= ctx["date"] and team in r.get("teams", {})),
                  key=lambda r: r["date"])
    if not rows or rows[-1]["date"] != ctx["date"]:
        raise ChartError(f"no fair-value price for {team} on {ctx['date']} yet")
    rows = [r for r in rows if r.get("season") == rows[-1].get("season")][-max(spec.last, 5):]
    if len(rows) < 3:
        raise ChartError(f"not enough fair-value history for {team} to chart")
    pts = [{"label": _short_date(r["date"]), "value": r["teams"][team]["price"], "hi": False} for r in rows]
    pts[-1]["hi"] = True
    return {"form": "time", "title": TEAM_NAMES.get(team, team), "team": team,
            "subtitle": f"Share price (NB¥), last {len(rows)} days", "points": pts, "decimals": 2}


def _highlight(ctx) -> set:
    return set(ctx.get("about") or [])


def _leaders(spec, ctx) -> dict:
    stat = _stat(spec)
    if stat not in LEADER_STATS:
        raise ChartError(f"leaders stat {spec.stat!r}: one of {', '.join(LEADER_STATS)}")
    from .award_race import current_leaders
    lst = current_leaders(STATS[stat][2], _season())[:spec.n]
    if len(lst) < 3:
        raise ChartError("not enough qualified players for a leaders chart")
    hi = _highlight(ctx)
    return {"form": "rank", "title": f"{STATS[stat][0].capitalize()} per game",
            "subtitle": f"League leaders, {_season()}",
            "points": [{"label": _name(p["name"]), "value": p["per"], "team": p["team"],
                        "hi": p["slug"] in hi} for p in lst], "decimals": 1}


def _award_race(spec, ctx) -> dict:
    from .award_race import AWARDS, AWARD_NAMES, current
    key = (spec.award or "").upper()
    if key not in AWARDS:
        raise ChartError(f"award {spec.award!r}: one of {', '.join(AWARDS)}")
    lst = current(key, _season())[:spec.n]
    if len(lst) < 3:
        raise ChartError(f"the {key} race has {len(lst)} qualified players; a chart needs 3")
    hi = _highlight(ctx)
    return {"form": "rank", "title": f"{AWARD_NAMES[key]} race", "subtitle": "The /awards/race formula score",
            "points": [{"label": _name(p["name"]), "value": p["score"], "team": p["team"],
                        "hi": p["slug"] in hi} for p in lst], "decimals": 2}


def _player_scoring(spec, ctx) -> dict:
    g = _game(ctx)
    team, p = _line_in(g, spec.slug)
    if not p:
        raise ChartError(f"{spec.slug} has no line in the tweet's game")
    tpm, ftm = p.get("tpm") or 0, p.get("ftm") or 0
    two = 2 * ((p.get("fgm") or 0) - tpm)
    parts = [("2-pointers", two), ("3-pointers", 3 * tpm), ("Free throws", ftm)]
    if sum(v for _, v in parts) <= 0:
        raise ChartError(f"{spec.slug} scored no points in the tweet's game")
    return {"form": "parts", "title": _name(p.get("player")), "team": team, "slug": spec.slug,
            "subtitle": f"Where his {p.get('pts')} points came from", "center": str(p.get("pts")),
            "points": [{"label": l, "value": v} for l, v in parts]}


def _team_scoring(spec, ctx) -> dict:
    g = _game(ctx)
    team = spec.team
    if team not in (g["home_team"], g["away_team"]):
        raise ChartError("team.scoring's `team` must be one of the tweet's `teams`")
    side = "home" if g["home_team"] == team else "away"
    lines = sorted((p for p in g[f"{side}_players"] if (p.get("pts") or 0) > 0), key=lambda p: -p["pts"])
    top, rest = lines[:5], sum(p["pts"] for p in lines[5:])
    pts = [{"label": _short(p.get("player")), "value": p["pts"]} for p in top]
    if rest:
        pts.append({"label": "Rest", "value": rest, "rest": True})
    return {"form": "parts", "title": TEAM_NAMES.get(team, team), "team": team,
            "subtitle": "Who scored the points", "center": str(g[f"{side}_score"]), "points": pts}


COMPARE = [("PTS", "pts"), ("REB", "reb"), ("AST", "ast"), ("STL", "stl"), ("BLK", "blk"), ("3PM", "tpm")]


def _players_compare(spec, ctx) -> dict:
    slugs = list(spec.slugs or [])
    if len(slugs) != 2 or slugs[0] == slugs[1]:
        raise ChartError("players.compare needs two different `slugs`")
    scope = (spec.scope or "game").lower()
    sides = []
    if scope == "game":
        g = _game(ctx)
        for s in slugs:
            team, p = _line_in(g, s)
            if not p:
                raise ChartError(f"{s} has no line in the tweet's game")
            sides.append({"name": _name(p.get("player")), "team": team, "slug": s,
                          "vals": [p.get(k) or 0 for _, k in COMPARE]})
        sub, dec = "Tonight's lines", 0
    elif scope == "season":
        from .award_race import players, season_rows, win_pct
        season = _season()
        rows = season_rows({season})
        by = {p["slug"]: p for p in players(rows, season, win_pct())}
        three: dict = {}
        for r in rows:
            if r.get("SEASON") == season:
                three[r.get("SLUG")] = three.get(r.get("SLUG"), 0.0) + float(r.get("3PM") or 0)
        for s in slugs:
            p = by.get(s)
            if not p or not p["G"]:
                raise ChartError(f"{s} has no games this season")
            vals = [p[c] / p["G"] for c in ("PTS", "REB", "AST", "STL", "BLK")] + [three.get(s, 0) / p["G"]]
            sides.append({"name": _name(p["name"]), "team": p["team"], "slug": s, "vals": vals})
        sub, dec = f"Per game, {season}", 1
    else:
        raise ChartError("players.compare scope is game or season")
    return {"form": "compare", "title": f"{_short(sides[0]['name'])} vs {_short(sides[1]['name'])}",
            "subtitle": sub, "sides": sides, "labels": [l for l, _ in COMPARE], "decimals": dec}


def _game_teams(spec, ctx) -> dict:
    g = _game(ctx)
    sides = []
    for side in ("away", "home"):
        ps = g[f"{side}_players"]
        tot = lambda k: sum(p.get(k) or 0 for p in ps)
        fga = tot("fga")
        sides.append({"name": TEAM_NAMES.get(g[f"{side}_team"], g[f"{side}_team"]), "team": g[f"{side}_team"],
                      "vals": [g[f"{side}_score"] or 0, tot("reb"), tot("ast"), tot("tpm"), tot("tov"),
                               round(100 * tot("fgm") / fga, 1) if fga else 0.0]})
    return {"form": "compare", "title": f"{g['away_team']} {g['away_score']}, {g['home_team']} {g['home_score']}",
            "subtitle": "Team totals", "sides": sides, "labels": ["PTS", "REB", "AST", "3PM", "TOV", "FG%"],
            "decimals": 0, "lower_better": {"TOV"}}


RESOLVE = {
    "player.games": _player_games, "player.seasons": _player_seasons, "team.games": _team_games,
    "team.price": _team_price, "leaders": _leaders, "award.race": _award_race,
    "player.scoring": _player_scoring, "team.scoring": _team_scoring,
    "players.compare": _players_compare, "game.teams": _game_teams,
}


def make_ctx(date: str, teams: list, about: list, cache: dict) -> dict:
    """What a series may read: the tweet's day, game and players, and the
    batch's shared data, loaded the first time a series asks."""
    def games():
        if "games" not in cache:
            from .boxscores import get_boxscores
            cache["games"] = get_boxscores(date=date, season=None)
        return cache["games"]

    def history():
        if "history" not in cache:
            from .fair_value import read_history
            cache["history"] = read_history()
        return cache["history"]
    return {"date": date, "teams": list(teams or []), "about": about, "games": games, "history": history}


def resolve(spec, ctx: dict) -> dict:
    """The series' data, checked against the shape. Raises ChartError."""
    fn = RESOLVE.get(spec.series)
    if not fn:
        raise ChartError(f"unknown series {spec.series!r}: one of {', '.join(SERIES)}")
    form = SERIES[spec.series][0]
    if spec.shape not in FORMS[form]:
        raise ChartError(f"{spec.series} is drawn as {' or '.join(FORMS[form])}, not {spec.shape}")
    data = fn(spec, ctx)
    data["shape"] = spec.shape
    return data


# ── Drawing ──────────────────────────────────────────────────────────────────

def _short_date(iso: str) -> str:
    from datetime import date as _d
    d = _d.fromisoformat(iso)
    return f"{d.strftime('%b')} {d.day}"


def _colour(team: Optional[str]):
    if not team:
        return SLOTS[0]
    from .tweet_images import _colour as team_colour
    return team_colour(team)


def _fmt(v: float, dec: int, signed: bool = False) -> str:
    s = f"{abs(v):,.{dec}f}" if dec else f"{abs(round(v)):,}"
    if v < 0:
        return "−" + s
    return ("+" + s) if signed and v > 0 else s


def _ticks(lo: float, hi: float):
    span = max(hi - lo, abs(hi) * 0.02, 0.5)
    raw = span / 4
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    return math.floor(lo / step) * step, math.ceil(hi / step) * step, step


def _header(img, d, data):
    from .tonight_card import _font, _fit, _paste_logo, _face, _initials, default_logo, default_headshot, WHITE
    x = 60
    if data.get("slug"):
        _face(img, default_headshot(data["slug"]), 104, 96, 46, _colour(data.get("team")), _initials(data["title"]))
        x = 172
    elif data.get("team"):
        _paste_logo(img, default_logo(data["team"]), 104, 96, 84)
        x = 172
    d = ImageDraw.Draw(img)
    d.text((x, 52), data["title"].upper(), font=_fit(d, data["title"].upper(), "display", 58, CARD_W - x - 60),
           fill=WHITE)
    d.text((x + 2, 120), data["subtitle"], font=_font("text", 26), fill=MUTED)
    return d


def _rounded_bar(d, x0, y0, x1, y1, fill, radius=4, up=True):
    """A bar with rounded data end only, square at the baseline."""
    if abs(y1 - y0) < 1 or abs(x1 - x0) < 1:
        return
    d.rounded_rectangle([x0, y0, x1, y1], radius=min(radius, abs(x1 - x0) / 2, abs(y1 - y0) / 2), fill=fill)
    # square off the baseline end
    if up is True:
        d.rectangle([x0, max(y0, y1 - radius), x1, y1], fill=fill)
    elif up is False:
        d.rectangle([x0, y0, x1, min(y1, y0 + radius)], fill=fill)
    else:  # horizontal, baseline on the left
        d.rectangle([x0, y0, min(x1, x0 + radius), y1], fill=fill)


def _draw_time(img, data):
    from .tonight_card import _font, WHITE
    d = ImageDraw.Draw(img)
    pts, dec = data["points"], data.get("decimals", 0)
    vals = [p["value"] for p in pts]
    n = len(vals)
    col = _colour(data.get("team"))
    left, right, top, bottom = 80, CARD_W - 70, 200, CARD_H - 96
    columns = data["shape"] == "columns"
    lo, hi = min(vals), max(vals)
    if columns:
        lo, hi = min(lo, 0), max(hi, 0)
    lo, hi, step = _ticks(lo, hi)
    if hi == lo:
        hi = lo + step
    y_of = lambda v: bottom - (bottom - top) * (v - lo) / (hi - lo)
    f_axis = _font("text", 20)
    v = lo
    while v <= hi + step / 1000:
        y = y_of(v)
        d.line([(left, y), (right, y)], fill=GRID if v else (70, 76, 92), width=1)
        d.text((left - 14, y), _fmt(v, dec if step != int(step) else 0), font=f_axis, fill=MUTED, anchor="rm")
        v += step
    label_all = n <= 16
    if columns:
        slot = (right - left) / n
        gap = max(4, slot * 0.28)
        base = y_of(0)
        for i, p in enumerate(pts):
            x0, x1 = left + i * slot + gap / 2, left + (i + 1) * slot - gap / 2
            y = y_of(p["value"])
            if data.get("polar"):
                fill = UP if p["value"] >= 0 else DOWN
                fill = fill if p["hi"] else tuple(int(c * 0.55 + 20) for c in fill)
            else:
                fill = col if p["hi"] else BAR_DIM
            _rounded_bar(d, x0, min(y, base), x1, max(y, base), fill, 4, up=p["value"] >= 0)
            cx = (x0 + x1) / 2
            if label_all or p["hi"]:
                ty = (y - 10) if p["value"] >= 0 else (y + 10)
                d.text((cx, ty), _fmt(p["value"], dec, data.get("signed")),
                       font=_font("display" if p["hi"] else "text", 30 if p["hi"] else 20),
                       fill=WHITE if p["hi"] else SOFT, anchor="ms" if p["value"] >= 0 else "mt")
            if label_all:
                d.text((cx, bottom + 16), p["label"], font=f_axis, fill=WHITE if p["hi"] else MUTED, anchor="mt")
    else:
        xs = [left + 20 + (right - left - 40) * i / (n - 1) for i in range(n)]
        ys = [y_of(v) for v in vals]
        # The area under the line, faint, in the series colour.
        fill = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
        ImageDraw.Draw(fill).polygon([(xs[0], bottom)] + list(zip(xs, ys)) + [(xs[-1], bottom)], fill=col + (38,))
        img.alpha_composite(fill)
        d = ImageDraw.Draw(img)
        d.line(list(zip(xs, ys)), fill=col, width=4, joint="curve")
        for i, p in enumerate(pts):
            if p["hi"]:
                r = 9
                d.ellipse([xs[i] - r - 3, ys[i] - r - 3, xs[i] + r + 3, ys[i] + r + 3], fill=INK)
                d.ellipse([xs[i] - r, ys[i] - r, xs[i] + r, ys[i] + r], fill=col)
                anchor = "rs" if i == n - 1 else ("ls" if i == 0 else "ms")
                d.text((xs[i], ys[i] - 20), _fmt(p["value"], dec, data.get("signed")),
                       font=_font("display", 34), fill=WHITE, anchor=anchor)
        if n <= 12:
            for i, p in enumerate(pts):
                d.text((xs[i], bottom + 16), p["label"], font=f_axis, fill=WHITE if p["hi"] else MUTED, anchor="mt")
        else:
            d.text((xs[0], bottom + 16), pts[0]["label"], font=f_axis, fill=MUTED, anchor="lt")
            d.text((xs[-1], bottom + 16), pts[-1]["label"], font=f_axis, fill=MUTED, anchor="rt")


def _draw_rank(img, data):
    from .tonight_card import _font, _fit, _paste_logo, default_logo, WHITE
    d = ImageDraw.Draw(img)
    pts, dec = data["points"], data.get("decimals", 1)
    if not any(p["hi"] for p in pts):
        pts[0]["hi"] = True   # nobody of the tweet's on the list: the leader carries the colour
    n = len(pts)
    top, bottom = 186, CARD_H - 60
    row = (bottom - top) / n
    bar_h = min(34, row * 0.62)
    x_rank, x_logo, x_name, x_bar, x_end = 70, 124, 160, 520, CARD_W - 150
    vmax = max(p["value"] for p in pts)
    vmin = min(0.0, min(p["value"] for p in pts))
    f_name = _font("text", min(28, int(row * 0.5)))
    f_val = _font("display", min(34, int(row * 0.6)))
    for i, p in enumerate(pts):
        cy = top + row * (i + 0.5)
        ink = WHITE if p["hi"] else SOFT
        d.text((x_rank, cy), str(i + 1), font=f_val, fill=MUTED, anchor="mm")
        if p.get("team"):
            _paste_logo(img, default_logo(p["team"]), x_logo, int(cy), int(min(44, row * 0.8)))
            d = ImageDraw.Draw(img)
        d.text((x_name, cy), p["label"], font=_fit(d, p["label"], "text", f_name.size, x_bar - x_name - 20),
               fill=ink, anchor="lm")
        w = (x_end - x_bar) * (p["value"] - vmin) / ((vmax - vmin) or 1)
        fill = _colour(p.get("team")) if p["hi"] else BAR_DIM
        _rounded_bar(d, x_bar, cy - bar_h / 2, x_bar + max(w, 3), cy + bar_h / 2, fill, 4, up=None)
        d.text((x_bar + max(w, 3) + 14, cy), _fmt(p["value"], dec), font=f_val, fill=ink, anchor="lm")


def _draw_parts(img, data):
    from .tonight_card import _font, WHITE
    d = ImageDraw.Draw(img)
    pts = data["points"]
    total = sum(p["value"] for p in pts) or 1
    cx, cy, r_out, r_in = 330, 400, 200, 120
    start = -90.0
    colours = []
    k = 0
    for p in pts:
        if p.get("rest"):
            colours.append(REST)
        else:
            colours.append(SLOTS[k % len(SLOTS)])
            k += 1
    for p, c in zip(pts, colours):
        sweep = 360 * p["value"] / total
        if sweep > 0:
            d.pieslice([cx - r_out, cy - r_out, cx + r_out, cy + r_out], start, start + sweep, fill=c)
        start += sweep
    # 2px surface gaps between slices, then the hole.
    start = -90.0
    for p in pts:
        a = math.radians(start)
        d.line([(cx + r_in * 0.9 * math.cos(a), cy + r_in * 0.9 * math.sin(a)),
                (cx + (r_out + 2) * math.cos(a), cy + (r_out + 2) * math.sin(a))], fill=INK, width=4)
        start += 360 * p["value"] / total
    d.ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], fill=INK)
    if data.get("center"):
        d.text((cx, cy - 6), data["center"], font=_font("display", 76), fill=WHITE, anchor="mm")
        d.text((cx, cy + 46), "PTS", font=_font("text", 20), fill=MUTED, anchor="mm")
    # Legend, every slice labelled: swatch, name, value, share.
    x, top = 620, 210
    row = min(64, (CARD_H - 80 - top) / len(pts))
    for i, (p, c) in enumerate(zip(pts, colours)):
        y = top + row * (i + 0.5)
        d.rounded_rectangle([x, y - 11, x + 22, y + 11], radius=4, fill=c)
        d.text((x + 40, y), p["label"], font=_font("text", 28), fill=WHITE, anchor="lm")
        d.text((CARD_W - 190, y), _fmt(p["value"], 0), font=_font("display", 34), fill=WHITE, anchor="rm")
        d.text((CARD_W - 60, y), f"{100 * p['value'] / total:.0f}%", font=_font("text", 26), fill=MUTED, anchor="rm")


def _draw_compare(img, data):
    from .tonight_card import _font, _fit, _paste_logo, _face, _initials, default_logo, default_headshot, WHITE
    d = ImageDraw.Draw(img)
    a, b = data["sides"]
    dec = data.get("decimals", 0)
    mid = CARD_W // 2
    # Side headers.
    for s, x, anchor in ((a, 90, "la"), (b, CARD_W - 90, "ra")):
        if s.get("slug"):
            _face(img, default_headshot(s["slug"]), x, 220, 40, _colour(s["team"]), _initials(s["name"]))
        else:
            _paste_logo(img, default_logo(s["team"]), x, 220, 76)
        d = ImageDraw.Draw(img)
        nx = x + 58 if anchor == "la" else x - 58
        d.text((nx, 220), s["name"], font=_fit(d, s["name"], "display", 36, mid - 200), fill=WHITE,
               anchor="lm" if anchor == "la" else "rm")
    top, bottom = 290, CARD_H - 50
    labels = data["labels"]
    row = (bottom - top) / len(labels)
    half = mid - 230
    lower = data.get("lower_better") or set()
    for i, lab in enumerate(labels):
        cy = top + row * (i + 0.5)
        va, vb = a["vals"][i], b["vals"][i]
        m = max(va, vb) or 1
        d.text((mid, cy), lab, font=_font("text", 22), fill=MUTED, anchor="mm")
        best = None if va == vb else ((va < vb) if lab in lower else (va > vb))
        for s, v, sign, win in ((a, va, -1, best is True), (b, vb, 1, best is False)):
            w = half * v / m
            x0 = mid + sign * 50
            x1 = x0 + sign * max(w, 3)
            fill = _colour(s["team"]) if win else BAR_DIM
            _rounded_bar(d, min(x0, x1), cy - 13, max(x0, x1), cy + 13, fill, 4, up=None)
            d.text((x1 + sign * 12, cy), _fmt(v, 1 if lab == "FG%" else dec),
                   font=_font("display", 30), fill=WHITE if win else SOFT, anchor="lm" if sign > 0 else "rm")


DRAW = {"time": _draw_time, "rank": _draw_rank, "parts": _draw_parts, "compare": _draw_compare}


def draw(data: dict) -> Image.Image:
    img = Image.new("RGBA", (CARD_W, CARD_H), INK + (255,))
    d = ImageDraw.Draw(img)
    if data["form"] != "compare":
        _header(img, d, data)
    else:
        from .tonight_card import _font, WHITE
        d.text((60, 52), data["title"].upper(), font=_font("display", 58), fill=WHITE)
        d.text((62, 120), data["subtitle"], font=_font("text", 26), fill=MUTED)
    DRAW[data["form"]](img, data)
    return img
