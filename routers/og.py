"""Open Graph heads for the pages that build themselves in the browser.

Seven pages on the site are one shell serving many items — an article, a player,
a proposal, a member, a game, a team's season, a playoff classic — with the item
fetched from the API after load:

    /news/view/?id=…      /players/?p=…      /proposals/view/?id=…   /members/{name}
    /boxscores/?date=…&game=AWAY-HOME     /recap/?team=…&season=…
    /nbntv-classics/?game=…  ?series=…  ?run=…

No link unfurler runs JavaScript, so all of them fetch the shell and see the
placeholder tags nbn-today/build/og_tags.py bakes into it. Every article
unfurled in Discord as the same "Article — NBN News" card; every player as the
same "Players — NBN" one. This module renders the head each of those items
should have had.

**It only gets used because nginx routes to it.** /etc/nginx/sites-enabled/nbn.today
carries a `$nbn_unfurler` map over `$http_user_agent` and rewrites the seven
paths to internal locations that proxy here; every other visitor gets the real
page, untouched. The map is **social unfurlers only, deliberately not search
engines** — these endpoints answer with a head-only stub, and nothing that
indexes pages should ever be handed one.

Three rules hold across all seven, and `tests/test_og.py` pins them:

  * **Nothing unpublished, ever.** A draft article, a draft proposal, an unknown
    id — all fall back to the page's own static card. A crawler that gets a 404
    shows no card at all, which is worse than a plain one, and a draft headline
    is not for a crawler either way.
  * **The fallback is read from the page, not restated here.** `_static_head`
    lifts the NBN:og block straight out of the shell on disk, so the generic
    card stays whatever og_tags.py last wrote and can't drift from it.
  * **An image that can't be made absolute is dropped.** Discord ignores a
    relative og:image and shows no picture at all, so the default card is the
    better answer.
"""
import csv
import html
import os
import re
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse

from .constants import DERIVED_DIR, logger
from .storage import read_csv
from .auth import load_members
from .players import load_player_bios, load_ovr, _build_team_map
from .news import _load_article, _md_excerpt, _article_teaser, _credited, _byline
from .proposals import load_proposals
from .discord import TEAM_NAMES
from .names import player_name
from .league_time import league_today
from season_clock import season_for_date
from .constants import SITE_DIR as _SITE_DIR

router = APIRouter()

SITE = "https://nbn.today"
# The docroot is a symlink to the live checkout; _static_head reads the shells
# out of it so the fallback card is whatever og_tags.py last wrote.
SITE_DIR = _SITE_DIR  # constants.SITE_DIR
DEFAULT_IMAGE = f"{SITE}/og-default.png"
TAGLINE = "Nothing But Net — fantasy basketball GM simulation league"

_OG_BLOCK_RE = re.compile(r"<!-- NBN:og -->(.*?)<!-- /NBN:og -->", re.S)
_TITLE_RE = re.compile(r"<title>([^<]*)</title>")
_DESC_RE = re.compile(r'<meta property="og:description" content="([^"]*)">')


def _esc(s) -> str:
    return html.escape(str(s), quote=True)


def _abs_url(url: Optional[str]) -> Optional[str]:
    """Absolute https URL for an image, or None if it can't be made one.

    Cover images, headshots and avatars are all supplied by members or scraped:
    an absolute URL, a site-relative path, or something unusable."""
    u = (url or "").strip()
    if u.startswith(("http://", "https://")):
        return u
    if u.startswith("/"):
        return SITE + u
    return None


def _document(*, title: str, desc: str, url: str, image: str, image_alt: str,
              og_type: str = "website", extra: Optional[list[str]] = None,
              color: str = "#111827") -> str:
    tags = [
        f'<meta name="description" content="{_esc(desc)}">',
        f'<meta property="og:type" content="{og_type}">',
        '<meta property="og:site_name" content="NBN">',
        f'<meta property="og:title" content="{_esc(title)}">',
        f'<meta property="og:description" content="{_esc(desc)}">',
        f'<meta property="og:url" content="{_esc(url)}">',
        f'<meta property="og:image" content="{_esc(image)}">',
    ]
    if image == DEFAULT_IMAGE:
        # Only the default card has known dimensions. A member's cover image or
        # a scraped headshot is whatever it is, and declaring a size we didn't
        # measure crops the preview.
        tags += ['<meta property="og:image:width" content="1200">',
                 '<meta property="og:image:height" content="630">']
    tags += [
        f'<meta property="og:image:alt" content="{_esc(image_alt)}">',
        '<meta name="twitter:card" content="summary_large_image">',
        f'<meta name="theme-color" content="{_esc(color)}">',   # Discord's bar beside the embed
    ]
    tags += extra or []
    head = "\n  ".join(tags)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n'
        '  <meta charset="UTF-8">\n'
        f"  <title>{_esc(title)}</title>\n"
        f'  <link rel="canonical" href="{_esc(url)}">\n'
        f"  {head}\n"
        "</head>\n<body>\n"
        f"  <h1>{_esc(title)}</h1>\n"
        f"  <p>{_esc(desc)}</p>\n"
        f'  <p><a href="{_esc(url)}">View this on NBN</a></p>\n'
        "</body>\n</html>\n"
    )


def _static_head(page_path: str) -> str:
    """The shell's own card, lifted from disk — what an unfurler sees today.

    Used whenever there is no item to render (no id, unknown id, unpublished).
    Reading it back out of the page rather than restating it here is the point:
    the generic card is og_tags.py's to define, and this can't drift from it."""
    shell = SITE_DIR / page_path.strip("/") / "index.html"
    try:
        text = shell.read_text()
        block = _OG_BLOCK_RE.search(text)
        if block:
            title = (_TITLE_RE.search(text) or [None, "NBN"])[1]
            desc = (_DESC_RE.search(block.group(1)) or [None, ""])[1]
            return (
                "<!DOCTYPE html>\n"
                '<html lang="en">\n<head>\n'
                '  <meta charset="UTF-8">\n'
                f"  <title>{_esc(title)}</title>\n"
                f"{block.group(1).rstrip()}\n"
                "</head>\n<body>\n"
                f"  <h1>{_esc(title)}</h1>\n"
                f"  <p>{_esc(html.unescape(desc))}</p>\n"
                f'  <p><a href="{SITE}{page_path}">View this on NBN</a></p>\n'
                "</body>\n</html>\n"
            )
        logger.warning("og: no NBN:og block in %s", shell)
    except OSError as exc:
        logger.warning("og: can't read %s — %s", shell, exc)
    return _document(title="NBN", desc=TAGLINE, url=f"{SITE}{page_path}",
                     image=DEFAULT_IMAGE, image_alt=TAGLINE)


# ── News ──────────────────────────────────────────────────────────────────────

def news_head(article_id: str) -> str:
    a = _load_article(article_id) if article_id else None
    if not a or a.get("status") != "published":
        return _static_head("/news/view/")

    title = (a.get("title") or "Untitled").strip()
    desc = _article_teaser(a, limit=200) or "Read the full story on NBN."
    author = _byline(a)
    extra = [f'<meta property="article:author" content="{_esc(n)}">' for n in _credited(a)]
    if a.get("published_at"):
        extra.append(f'<meta property="article:published_time" content="{_esc(a["published_at"])}">')
    extra += [f'<meta property="article:tag" content="{_esc(t)}">' for t in a.get("tags") or []]
    return _document(
        title=f"{title} — NBN News",
        desc=f"By {author}. {desc}" if author else desc,
        url=f"{SITE}/news/view/?id={a['id']}",
        image=_abs_url(a.get("cover_image")) or DEFAULT_IMAGE,
        image_alt=title,
        og_type="article",
        extra=extra,
    )


# ── Players ───────────────────────────────────────────────────────────────────

def _age(dob: Optional[str]) -> Optional[int]:
    try:
        born = date.fromisoformat(dob)
    except (TypeError, ValueError):
        return None
    today = league_today()
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def _career_line(slug: str) -> Optional[str]:
    """'25.4 PPG, 5.1 RPG, 6.3 APG over 412 games' from the build's season totals.

    player_seasons.csv is ~1MB and this scans it, which is fine for a request
    that only ever comes from an unfurler. It is build output: a player with no
    NBN games simply isn't in it, and neither is one whose games predate a
    rebuild, so every part of this is optional."""
    path = DERIVED_DIR / "players" / "player_seasons.csv"
    g = pts = reb = ast = 0
    try:
        with path.open(newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("SLUG") != slug:
                    continue
                try:
                    g += int(row["G"] or 0)
                    pts += int(row["PTS"] or 0)
                    reb += int(row["REB"] or 0)
                    ast += int(row["AST"] or 0)
                except (KeyError, ValueError):
                    continue
    except OSError:
        return None
    if not g:
        return None
    return (f"{pts / g:.1f} PPG, {reb / g:.1f} RPG, {ast / g:.1f} APG "
            f"over {g} game{'s' if g != 1 else ''}")


def player_head(slug: str) -> str:
    bios = load_player_bios() if slug else {}
    bio = bios.get(slug)
    if not bio:
        return _static_head("/players/")

    name = player_name(bio.get("name", "")) or slug
    bits = []
    if bio.get("pos"):
        bits.append("/".join(bio["pos"]))
    if bio.get("height"):
        bits.append(bio["height"])
    age = _age(bio.get("dob"))
    if age is not None:
        bits.append(f"{age} years old")
    team = _build_team_map().get(slug)
    if team:
        bits.append(TEAM_NAMES.get(team, team))
    ovr = (load_ovr().get(slug) or [{}])[-1].get("ovr")
    if ovr:
        bits.append(f"{ovr} OVR")

    desc = " · ".join(bits)
    career = _career_line(slug)
    if career:
        desc = f"{desc} — {career}." if desc else f"{career}."
    return _document(
        title=f"{name} — NBN",
        desc=desc or f"{name} on NBN: career stats, contract, ratings, awards and game logs.",
        url=f"{SITE}/players/?p={slug}",
        image=_abs_url(bio.get("photo_url")) or DEFAULT_IMAGE,
        image_alt=name,
        og_type="profile",
    )


# ── Proposals ─────────────────────────────────────────────────────────────────

_PROPOSAL_STATE = {
    "submitted": "Awaiting a vote",
    "voting": "Voting open",
    "closed": "Voting closed",
}


def proposal_head(proposal_id: str) -> str:
    proposals = load_proposals() if proposal_id else []
    p = next((x for x in proposals if x.get("id") == proposal_id), None)
    # A draft is visible to its author alone (GET /api/proposals/{id} 403s for
    # everyone else), and an unfurler is nobody.
    if not p or p.get("status", "draft") == "draft":
        return _static_head("/proposals/view/")

    title = (p.get("title") or "Untitled").strip()
    number = p.get("number")
    heading = f"Proposal {number}: {title}" if number else title

    # Only what the API shows an unauthenticated caller: a live tally is
    # privileged (`live_results` in _proposal_view), so the state line stops at
    # the outcome, which is public once a proposal is decided.
    state = _PROPOSAL_STATE.get(p.get("status"), "")
    if p.get("outcome"):
        state = p["outcome"].capitalize()
    lead = " · ".join(x for x in (state, f"by {p['author']}" if p.get("author") else "") if x)
    body = _md_excerpt(p.get("body", ""), limit=200)
    return _document(
        title=f"{heading} — NBN",
        desc=f"{lead}. {body}" if body else f"{lead}.",
        url=f"{SITE}/proposals/view/?id={p['id']}",
        image=DEFAULT_IMAGE,
        image_alt=TAGLINE,
        og_type="article",
    )


# ── Members ───────────────────────────────────────────────────────────────────

def _owner_record(name: str) -> Optional[dict]:
    """That member's row in the build's owner_stats.csv, if they have one.

    Keyed by the same member name — build/sync_owners.py generates owners.csv
    from members.json tenures, so the two agree by construction. A member who
    has never owned a team has no row, which is not an error."""
    path = DERIVED_DIR / "data" / "owner_stats.csv"
    try:
        _, rows = read_csv(path)
    except OSError:
        return None
    return next((r for r in rows if r.get("owner") == name), None)


def member_head(name: str) -> str:
    name = (name or "").strip()
    members = load_members() if name else {}
    m = members.get(name)
    if m is None:
        # Member names are the URL, so try a case-insensitive match before
        # giving up — /members/Bryn and /members/bryn are the same person.
        match = next((k for k in members if k.lower() == name.lower()), None)
        if match is None:
            return _static_head("/members/profile/")
        name, m = match, members[match]

    tenures = m.get("tenures") or []
    current = next((t for t in tenures if not t.get("end")), None)
    bits = []
    if current and current.get("team"):
        role = current.get("position") or "owner"
        bits.append(f"{role.capitalize()} of the {TEAM_NAMES.get(current['team'], current['team'])}")
    elif tenures:
        teams = [t["team"] for t in tenures if t.get("team")]
        if teams:
            bits.append("Formerly " + ", ".join(dict.fromkeys(teams)))

    rec = _owner_record(name)
    if rec:
        seasons = rec.get("seasons")
        if seasons:
            bits.append(f"{seasons} season{'s' if seasons != '1' else ''}")
        if rec.get("reg_w") and rec.get("reg_l"):
            bits.append(f"{rec['reg_w']}-{rec['reg_l']}")
        rings = rec.get("championships")
        if rings and rings not in ("0", ""):
            bits.append(f"{rings} championship{'s' if rings != '1' else ''}")

    avatar = f"{SITE}/api/members/{name}/avatar" if m.get("has_avatar") else None
    return _document(
        title=f"{name} — NBN",
        desc=" · ".join(bits) or f"{name}'s NBN profile — tenures, achievements and league history.",
        url=f"{SITE}/members/{name}",
        image=_abs_url(avatar) or DEFAULT_IMAGE,
        image_alt=name,
        og_type="profile",
    )


# ── Box scores ────────────────────────────────────────────────────────────────

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _season_for_date(d: str) -> str:
    """The league year a game date falls in: season_clock's rule, rollover
    overrides included, the same one the box score commit files games by."""
    return season_for_date(d)


def _games_on(d: str) -> list[dict]:
    # Imported here, not at the top: boxscores pulls in the stats build, which
    # nothing else in this module needs.
    from .boxscores import get_boxscores
    return get_boxscores(date=d, season=_season_for_date(d))


def _top_line(players: list[dict]) -> Optional[str]:
    """'Jayson Tatum 34 pts, 9 reb, 5 ast' — the side's top scorer."""
    on = [p for p in players or [] if (p.get("min") or 0) > 0]
    if not on:
        return None
    p = max(on, key=lambda x: (x.get("pts", 0), x.get("reb", 0) + x.get("ast", 0)))
    return f"{player_name(p.get('player', ''))} {p.get('pts', 0)} pts, {p.get('reb', 0)} reb, {p.get('ast', 0)} ast"


def boxscore_head(d: str, game: str) -> str:
    """One game's card: the final score, and each side's top scorer.

    `game` is AWAY-HOME, matched on the two teams in either order (the page
    does the same, since a schedule and a box score can disagree on which side
    was home). Only committed box scores exist, so there is nothing
    unpublished to guard; an unknown game falls back to the page's card."""
    teams = sorted(t for t in (game or "").upper().split("-") if t)
    if not _DATE_RE.match(d or "") or len(teams) != 2:
        return _static_head("/boxscores/")
    try:
        games = _games_on(d)
    except Exception as exc:  # a crawler should get a card, never a 500
        logger.warning("og: box scores for %s — %s", d, exc)
        games = []
    g = next((x for x in games if sorted((x["home_team"], x["away_team"])) == teams), None)
    if not g or g.get("home_score") is None:
        return _static_head("/boxscores/")

    away, home = g["away_team"], g["home_team"]
    a, h = g["away_score"], g["home_score"]
    winner = home if h > a else away
    day = date.fromisoformat(d).strftime("%b %-d, %Y")
    stage = "Playoffs" if g.get("gametype") == "PLAYOFF" else "Final"
    lines = [f"{t}: {line}" for t, line in ((away, _top_line(g.get("away_players"))),
                                             (home, _top_line(g.get("home_players")))) if line]
    desc = f"{stage} · {day}"
    if lines:
        desc += " — " + " · ".join(lines)
    return _document(
        title=f"{away} {a}, {home} {h} — NBN",
        desc=desc,
        url=f"{SITE}/boxscores/?date={d}&game={away}-{home}",
        image=f"{SITE}/og/team-{winner.lower()}.png",
        image_alt=f"{TEAM_NAMES.get(winner, winner)} — Nothing But Net",
    )


# ── Season recaps ─────────────────────────────────────────────────────────────

_RESULT = {"Champion": "Won the championship", "Runner-Up": "Lost in the Finals",
           "Conf Finals": "Reached the conference finals", "Second Round": "Reached the second round",
           "First Round": "Lost in the first round", "Missed": "Missed the playoffs"}
_SEASON_RE = re.compile(r"^\d{2}-\d{2}$")


def _team_season(team: str, season: str) -> Optional[dict]:
    try:
        _, rows = read_csv(DERIVED_DIR / "data" / f"{team.lower()}-seasons.csv")
    except OSError:
        return None
    return next((r for r in rows if r.get("SEASON") == season), None)


def _season_leader(team: str, season: str) -> Optional[str]:
    """'CJ McCollum 19.6 PPG' — the team's top player that season by total Game Score."""
    best = None
    try:
        with (DERIVED_DIR / "players" / "player_seasons.csv").open(newline="") as fh:
            for r in csv.DictReader(fh):
                if r.get("SEASON") != season or r.get("TEAM") != team:
                    continue
                try:
                    g, gmsc, pts = int(r["G"] or 0), float(r["GMSC"] or 0), int(r["PTS"] or 0)
                except (KeyError, ValueError):
                    continue
                if g and (best is None or gmsc > best[0]):
                    best = (gmsc, r.get("PLAYER", ""), pts / g)
    except OSError:
        return None
    return f"{player_name(best[1])} {best[2]:.1f} PPG" if best else None


def recap_head(team: str, season: str) -> str:
    team = (team or "").upper()
    if team not in TEAM_NAMES or not _SEASON_RE.match(season or ""):
        return _static_head("/recap/")
    row = _team_season(team, season)
    if not row:
        return _static_head("/recap/")
    label = f"20{season[:2]}–{season[3:]}"
    name = TEAM_NAMES[team]
    bits = [f"{row.get('W')}–{row.get('L')}"]
    if row.get("SEED"):
        bits.append(f"{row['SEED'].replace('-', ' ')} seed")
    if row.get("PLAYOFF_RESULT"):
        bits.append(_RESULT.get(row["PLAYOFF_RESULT"], row["PLAYOFF_RESULT"]))
    leader = _season_leader(team, season)
    desc = " · ".join(bits) + (f". Led by {leader}." if leader else ".")
    return _document(
        title=f"{label} {name} — Season Recap",
        desc=desc,
        url=f"{SITE}/recap/?team={team}&season={season}",
        image=f"{SITE}/og/team-{team.lower()}.png",
        image_alt=f"{name} — Nothing But Net",
    )


# ── NBNTV Classics ────────────────────────────────────────────────────────────

_ROUND = {1: "First Round", 2: "Conf Semis", 3: "Conf Finals", 4: "Finals"}
_RUN_END = {1: "Lost in the first round", 2: "Lost in the conf semis",
            3: "Lost in the conf finals", 4: "Lost in the Finals"}
_CLASSICS = "/nbntv-classics/"


def _playoff_rows(season: str, team: str = "", slug: str = "") -> list[dict]:
    """Playoff game lines for a slice, best Game Score first (game_highs' index)."""
    from .game_highs import get_index   # lazy: pulls in the stats build, like _games_on
    index, _key = get_index()
    ok = index.filter(gametype="po", season=season, team=team, slugs={slug} if slug else None)
    return index.top_games("GMSC", ok, 1000)


def _playoff_series(season: str) -> list[dict]:
    """A season's finished series, as the Classics page reads them."""
    _, rows = read_csv(DERIVED_DIR / "nbntv-classics" / "playoff-series-margins.csv")
    return [r for r in rows if r.get("SEASON") == season]


def _color(team: str) -> str:
    from .tonight import _team_colors
    return (_team_colors().get(team) or {}).get("primary") or "#111827"


def _nick(team: str) -> str:
    name = TEAM_NAMES.get(team, team)
    return "Trail Blazers" if team == "POR" else name.rsplit(" ", 1)[-1]


def _stat_line(line: dict) -> str:
    """'80 pts, 8 reb, 11 ast, 9 threes' — zeroes left out."""
    words = (("P", "pts"), ("R", "reb"), ("A", "ast"), ("S", "stl"), ("B", "blk"), ("3PM", "threes"))
    return ", ".join(f"{line[k]} {w}" for k, w in words if line[k])


def _classics_document(title: str, desc: str, query: str, team: str) -> str:
    return _document(title=f"{title} — NBNTV Classics", desc=desc, url=f"{SITE}{_CLASSICS}?{query}",
                     image=f"{SITE}/og/team-{team.lower()}.png",
                     image_alt=f"{TEAM_NAMES.get(team, team)} — Nothing But Net", color=_color(team))


def _classic_game(key: str) -> Optional[str]:
    d, _, slug = key.partition("_")
    if not _DATE_RE.match(d) or not slug:
        return None
    r = next((x for x in _playoff_rows(_season_for_date(d), slug=slug) if x["date"] == d), None)
    if not r:
        return None
    line = r["line"]
    day = date.fromisoformat(d).strftime("%b %-d, %Y")
    game = f", Game {r['game']}" if r["game"] else ""
    desc = (f"{r['team']} {r['team_pts']}, {r['opp']} {r['opp_pts']} · {r['season']} "
            f"{_ROUND.get(r['round'], 'Playoffs')}{game} · {day}. {_stat_line(line)} on "
            f"{line['FGM']}-{line['FGA']} shooting. Game Score {line['GMSC']:.1f}.")
    return _classics_document(f"{player_name(r['player'])}, {line['P']} points", desc,
                              f"game={d}_{slug}&team={r['team']}", r["team"])


def _classic_series(key: str) -> Optional[str]:
    season, *pair = key.split("_")
    pair = sorted(t.upper() for t in pair)
    s = next((x for x in _playoff_series(season) if [x["T1"], x["T2"]] == pair), None)
    if not s:
        return None
    won = s["WINNER"]
    lost = s["T2"] if won == s["T1"] else s["T1"]
    wins = sorted((int(s["T1_W"]), int(s["T2_W"])), reverse=True)
    best = next((r for r in _playoff_rows(season, team=won) if r["opp"] == lost), None)
    other = next((r for r in _playoff_rows(season, team=lost) if r["opp"] == won), None)
    top = max((r for r in (best, other) if r), key=lambda r: r["value"], default=None)
    desc = f"{season} {_ROUND.get(int(s['ROUND']), 'Playoffs')} · average margin {float(s['AVG_MARGIN']):.1f}."
    if top:
        desc += f" Best game: {player_name(top['player'])}, {_stat_line(top['line'])} in Game {top['game']}."
    return _classics_document(f"{_nick(won)} beat {_nick(lost)} {wins[0]}-{wins[1]}", desc,
                              f"series={season}_{s['T1']}_{s['T2']}", won)


def _classic_run(key: str) -> Optional[str]:
    season, _, slug = key.partition("_")
    rows = _playoff_rows(season, slug=slug) if _SEASON_RE.match(season) and slug else []
    if not rows:
        return None
    team, n = rows[0]["team"], len(rows)
    avg = {k: sum(r["line"][k] for r in rows) / n for k in ("P", "R", "A")}
    high = max(r["line"]["P"] for r in rows)
    series = [s for s in _playoff_series(season) if team in (s["T1"], s["T2"])]
    last = max(series, key=lambda s: int(s["ROUND"]), default=None)
    end = ""
    if last and last["WINNER"] != team:
        end = f" {_RUN_END[int(last['ROUND'])]}."
    elif last and int(last["ROUND"]) == 4:
        end = " Won the championship."
    desc = (f"{avg['P']:.1f} pts, {avg['R']:.1f} reb, {avg['A']:.1f} ast in {n} "
            f"{'game' if n == 1 else 'games'} for the {_nick(team)}. High of {high}.{end}")
    return _classics_document(f"{player_name(rows[0]['player'])}, {season} playoffs", desc,
                              f"run={season}_{slug}", team)


def classics_head(game: str = "", series: str = "", run: str = "") -> str:
    """One performance, one series or one player's postseason; else the page's card."""
    doc = None
    try:
        if game:
            doc = _classic_game(game)
        elif series:
            doc = _classic_series(series)
        elif run:
            doc = _classic_run(run)
    except Exception as exc:  # a crawler should get a card, never a 500
        logger.warning("og: classics %s — %s", game or series or run, exc)
    return doc or _static_head(_CLASSICS)


# ── Routes ────────────────────────────────────────────────────────────────────

_HEADERS = {"Cache-Control": "public, max-age=300"}


@router.get("/api/og/news", response_class=HTMLResponse)
def og_news(id: str = Query("")):
    return HTMLResponse(news_head(id), headers=_HEADERS)


@router.get("/api/og/player", response_class=HTMLResponse)
def og_player(p: str = Query("")):
    return HTMLResponse(player_head(p), headers=_HEADERS)


@router.get("/api/og/proposal", response_class=HTMLResponse)
def og_proposal(id: str = Query("")):
    return HTMLResponse(proposal_head(id), headers=_HEADERS)


@router.get("/api/og/member", response_class=HTMLResponse)
def og_member(name: str = Query("")):
    return HTMLResponse(member_head(name), headers=_HEADERS)


@router.get("/api/og/boxscore", response_class=HTMLResponse)
def og_boxscore(date: str = Query(""), game: str = Query("")):
    return HTMLResponse(boxscore_head(date, game), headers=_HEADERS)


@router.get("/api/og/recap", response_class=HTMLResponse)
def og_recap(team: str = Query(""), season: str = Query("")):
    return HTMLResponse(recap_head(team, season), headers=_HEADERS)


@router.get("/api/og/classics", response_class=HTMLResponse)
def og_classics(game: str = Query(""), series: str = Query(""), run: str = Query("")):
    return HTMLResponse(classics_head(game, series, run), headers=_HEADERS)
