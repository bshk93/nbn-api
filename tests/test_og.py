"""Regression tests for the link-preview heads behind the client-side pages
(GET /api/og/{news,player,proposal,member} — routers/og.py).

Four pages are one shell serving many items, so an unfurler that fetches one
sees only the shell's placeholder tags and every item gets the same card. nginx
sends known unfurlers to these endpoints instead. What must keep being true:

  * the item's own title, description and image reach the tags — the point;
  * nothing unpublished leaks: a draft article, a draft proposal, an unknown id
    and a missing id all fall back to the page's own static card;
  * the fallback is lifted from the shell on disk, not restated in Python, so
    it can't drift from what build/og_tags.py wrote;
  * an image that can't be made absolute is dropped rather than emitted —
    Discord ignores a relative og:image and would show no picture at all;
  * a proposal card never shows a live tally, which is privileged;
  * everything is escaped, since titles, tags and member names are user input.

    venv/bin/python -m tests.test_og
"""
from __future__ import annotations

import html
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.og as og  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def meta(doc: str, prop: str) -> str | None:
    m = re.search(rf'<meta property="{re.escape(prop)}" content="([^"]*)">', doc)
    return m.group(1) if m else None


# ── A fake docroot, so the static fallback is exercised for real ──────────────

SITE_DIR = Path(tempfile.mkdtemp())
og.SITE_DIR = SITE_DIR

SHELLS = {
    "news/view": ("Article — NBN News", "An article from NBN News."),
    "players": ("Players — NBN", "Every player in NBN — career stats and contracts."),
    "proposals/view": ("Proposal — NBN", "A rule proposal before the NBN league."),
    "members/profile": ("Member — NBN", "An NBN member’s tenures and league history."),
    "boxscores": ("Box Scores — NBN", "Every NBN box score."),
    "nbntv-classics": ("NBN | NBNTV Classics", "The greatest playoff performances."),
    "recap": ("Season Recap — NBN", "One NBN team’s season on a page."),
}
for path, (title, desc) in SHELLS.items():
    d = SITE_DIR / path
    d.mkdir(parents=True)
    (d / "index.html").write_text(
        f"<!DOCTYPE html>\n<html>\n<head>\n  <title>{title}</title>\n"
        "  <!-- NBN:og -->\n"
        f'  <meta name="description" content="{desc}">\n'
        '  <meta property="og:type" content="website">\n'
        f'  <meta property="og:title" content="{title}">\n'
        f'  <meta property="og:description" content="{desc}">\n'
        '  <meta property="og:image" content="https://nbn.today/og-default.png">\n'
        "  <!-- /NBN:og -->\n</head>\n<body></body>\n</html>\n")

print("static fallback comes from the shell on disk")
doc = og._static_head("/players/")
check("title", "<title>Players — NBN</title>" in doc)
check("og:title is the shell's", meta(doc, "og:title") == "Players — NBN")
check("og:description is the shell's",
      meta(doc, "og:description") == "Every player in NBN — career stats and contracts.")
check("a missing shell still yields a card, not an exception",
      meta(og._static_head("/nope/"), "og:title") == "NBN")

# ── News ──────────────────────────────────────────────────────────────────────

ARTICLES = [
    {"id": "a1", "status": "published", "title": "Hawks fleece the Kings",
     "body": "# Deadline\n\nThe **Hawks** landed [a star](/players/?p=x) for two firsts.",
     "author": "bryn", "tags": ["Trades", "ATL"], "cover_image": "/img/hawks.png",
     "published_at": "2026-08-24T12:00:00+00:00"},
    {"id": "a2", "status": "draft", "title": "Secret scoop nobody should see",
     "body": "Not published.", "author": "bryn", "tags": [], "cover_image": None},
    {"id": "a3", "status": "submitted", "title": "Also not public",
     "body": "In the queue.", "author": "bryn", "tags": [], "cover_image": None},
    {"id": "a4", "status": "published", "title": 'Quote "trouble" & <script>',
     "body": "Body.", "author": "bryn", "tags": [], "cover_image": "img/relative.png"},
]
og._load_article = lambda aid: next((dict(a) for a in ARTICLES if a["id"] == aid), None)

print("\nnews — published article")
doc = og.news_head("a1")
check("headline", meta(doc, "og:title") == "Hawks fleece the Kings — NBN News")
check("og:type article", meta(doc, "og:type") == "article")
check("url keeps the id", meta(doc, "og:url") == "https://nbn.today/news/view/?id=a1")
check("byline leads the description", meta(doc, "og:description").startswith("By bryn. "))
check("body is demarkdowned into the description",
      "Deadline The Hawks landed a star for two firsts." in meta(doc, "og:description"))
check("cover image made absolute", meta(doc, "og:image") == "https://nbn.today/img/hawks.png")
check("no invented dimensions on a real cover", meta(doc, "og:image:width") is None)
check("article:author", meta(doc, "article:author") == "bryn")
check("article:published_time", meta(doc, "article:published_time") == "2026-08-24T12:00:00+00:00")
check("one article:tag each", doc.count('property="article:tag"') == 2)
check("canonical", 'rel="canonical" href="https://nbn.today/news/view/?id=a1"' in doc)

print("\nnews — nothing unpublished leaks")
for name, aid in [("draft", "a2"), ("submitted", "a3"), ("unknown id", "zz"), ("no id", "")]:
    doc = og.news_head(aid)
    check(f"{name} → the shell's card", meta(doc, "og:title") == "Article — NBN News")
check("a draft's headline appears nowhere", "Secret scoop" not in og.news_head("a2"))
check("a submitted headline appears nowhere", "Also not public" not in og.news_head("a3"))

print("\nnews — hostile input")
doc = og.news_head("a4")
check("quotes and brackets escaped",
      meta(doc, "og:title") == "Quote &quot;trouble&quot; &amp; &lt;script&gt; — NBN News")
check("no raw script tag in the document", "<script>" not in doc)
check("unresolvable cover falls back to the default card",
      meta(doc, "og:image") == "https://nbn.today/og-default.png")
check("the default card declares its known size", meta(doc, "og:image:width") == "1200")

# ── Players ───────────────────────────────────────────────────────────────────

BIOS = {
    "curry-stephen": {"name": "CURRY, STEPHEN", "pos": ["PG", "SG"], "dob": "1988-03-14",
                      "height": "6'2\"", "photo_url": "https://cdn.nba.com/curry.png"},
    "nobody-jim": {"name": "NOBODY, JIM", "pos": [], "dob": None, "photo_url": ""},
}
og.load_player_bios = lambda: dict(BIOS)
og.load_ovr = lambda: {"curry-stephen": [{"date": "2026-01-01", "ovr": 90},
                                         {"date": "2026-08-01", "ovr": 96}]}
og._build_team_map = lambda: {"curry-stephen": "GSW"}
og._career_line = lambda slug: "25.4 PPG, 5.1 RPG, 6.3 APG over 412 games" if slug == "curry-stephen" else None

print("\nplayer")
doc = og.player_head("curry-stephen")
check("name is flipped to first-last", meta(doc, "og:title") == "Stephen Curry — NBN")
check("url keeps the slug", meta(doc, "og:url") == "https://nbn.today/players/?p=curry-stephen")
desc = meta(doc, "og:description")
check("positions", desc.startswith("PG/SG · "))
check("team is spelled out", "Golden State Warriors" in desc)
check("current OVR is the last entry, not the first", "96 OVR" in desc and "90 OVR" not in desc)
check("career line", desc.endswith("25.4 PPG, 5.1 RPG, 6.3 APG over 412 games."))
check("headshot is the card", meta(doc, "og:image") == "https://cdn.nba.com/curry.png")
check("og:type profile", meta(doc, "og:type") == "profile")

doc = og.player_head("nobody-jim")
check("a bare bio still gets a sentence", meta(doc, "og:description").startswith("Jim Nobody on NBN"))
check("and the default card", meta(doc, "og:image") == "https://nbn.today/og-default.png")
check("unknown slug → the shell's card", meta(og.player_head("who-what"), "og:title") == "Players — NBN")
check("no slug → the shell's card", meta(og.player_head(""), "og:title") == "Players — NBN")

# ── Proposals ─────────────────────────────────────────────────────────────────

PROPOSALS = [
    {"id": "p1", "number": 12, "title": "Adopt the new lottery rules", "status": "voting",
     "author": "bryn", "body": "SUMMARY\n\n- Adopt the **new** draft rules.", "outcome": None,
     "votes": {"a": "for", "b": "against"}},
    {"id": "p2", "number": 9, "title": "Raise the roster floor", "status": "closed",
     "author": "kim", "body": "Body.", "outcome": "passed", "votes": {"a": "for"}},
    {"id": "p3", "number": None, "title": "Half-finished idea", "status": "draft",
     "author": "bryn", "body": "Body.", "outcome": None, "votes": {}},
]
og.load_proposals = lambda: [dict(p) for p in PROPOSALS]

print("\nproposal")
doc = og.proposal_head("p1")
check("number is in the title", meta(doc, "og:title") == "Proposal 12: Adopt the new lottery rules — NBN")
check("state and author lead", meta(doc, "og:description").startswith("Voting open · by bryn."))
check("body follows", "Adopt the new draft rules." in meta(doc, "og:description"))
check("no live tally in the card", "for" not in meta(doc, "og:description").split("·")[0])
check("url keeps the id", meta(doc, "og:url") == "https://nbn.today/proposals/view/?id=p1")
doc = og.proposal_head("p2")
check("a decided proposal shows its outcome", meta(doc, "og:description").startswith("Passed · by kim."))
check("draft → the shell's card", meta(og.proposal_head("p3"), "og:title") == "Proposal — NBN")
check("a draft's title appears nowhere", "Half-finished" not in og.proposal_head("p3"))
check("unknown id → the shell's card", meta(og.proposal_head("zz"), "og:title") == "Proposal — NBN")

# ── Members ───────────────────────────────────────────────────────────────────

MEMBERS = {
    "bryn": {"roles": ["admin"], "has_avatar": True,
             "tenures": [{"team": "ORL", "start": "2020-07-01", "end": "2022-07-25", "position": "owner"},
                         {"team": "GSW", "start": "2022-07-25", "end": None, "position": "owner"}]},
    "AJGoh": {"roles": [], "has_avatar": False,
              "tenures": [{"team": "ORL", "start": "2020-07-01", "end": "2022-07-25", "position": "owner"}]},
    "newbie": {"roles": [], "has_avatar": False, "tenures": []},
}
og.load_members = lambda: {k: dict(v) for k, v in MEMBERS.items()}
og._owner_record = lambda name: {"owner": "bryn", "seasons": "6", "reg_w": "210",
                                 "reg_l": "182", "championships": "1"} if name == "bryn" else None

print("\nmember")
doc = og.member_head("bryn")
check("title", meta(doc, "og:title") == "bryn — NBN")
desc = meta(doc, "og:description")
check("current team, spelled out", desc.startswith("Owner of the Golden State Warriors"))
check("seasons and record", "6 seasons · 210-182" in desc)
check("championships pluralised for one", "1 championship" in desc and "1 championships" not in desc)
check("avatar is the card", meta(doc, "og:image") == "https://nbn.today/api/members/bryn/avatar")
check("url is path-based", meta(doc, "og:url") == "https://nbn.today/members/bryn")

doc = og.member_head("AJGoh")
check("a former owner reads as former", meta(doc, "og:description") == "Formerly ORL")
check("no avatar → default card", meta(doc, "og:image") == "https://nbn.today/og-default.png")
check("a member with no tenure still gets a sentence",
      html.unescape(meta(og.member_head("newbie"), "og:description")).startswith("newbie's NBN profile"))
check("name matching is case-insensitive", meta(og.member_head("BRYN"), "og:title") == "bryn — NBN")
check("unknown member → the shell's card", meta(og.member_head("ghost"), "og:title") == "Member — NBN")
check("no name → the shell's card", meta(og.member_head(""), "og:title") == "Member — NBN")

# ── Box scores ────────────────────────────────────────────────────────────────

def _pl(name, mins, pts, reb, ast):
    return {"player": name, "min": mins, "pts": pts, "reb": reb, "ast": ast}

GAMES = {
    "2026-10-20": [{"home_team": "DET", "away_team": "BOS", "home_score": 94, "away_score": 112,
                    "gametype": "REG",
                    "away_players": [_pl("TATUM, JAYSON", 36, 34, 9, 5), _pl("BROWN, JAYLEN", 34, 22, 4, 3),
                                     _pl("BENCH, DNP", 0, 0, 0, 0)],
                    "home_players": [_pl("CUNNINGHAM, CADE", 37, 28, 6, 10)]}],
    "2026-04-30": [{"home_team": "NYK", "away_team": "MIA", "home_score": 101, "away_score": 99,
                    "gametype": "PLAYOFF", "away_players": [], "home_players": []}],
}
seen_seasons = []
def _fake_games(d):
    seen_seasons.append(og._season_for_date(d))
    return GAMES.get(d, [])
og._games_on = _fake_games

print("\nbox score")
doc = og.boxscore_head("2026-10-20", "BOS-DET")
check("final score is the title", meta(doc, "og:title") == "BOS 112, DET 94 — NBN")
desc = html.unescape(meta(doc, "og:description"))
check("date and stage lead", desc.startswith("Final · Oct 20, 2026"))
check("each side's top scorer", "BOS: Jayson Tatum 34 pts, 9 reb, 5 ast" in desc
      and "DET: Cade Cunningham 28 pts, 6 reb, 10 ast" in desc)
check("the winner's team card is the image", meta(doc, "og:image") == "https://nbn.today/og/team-bos.png")
check("url is canonical away-home", meta(doc, "og:url") == "https://nbn.today/boxscores/?date=2026-10-20&amp;game=BOS-DET")
check("teams match in either order", meta(og.boxscore_head("2026-10-20", "det-bos"), "og:title") == "BOS 112, DET 94 — NBN")
doc = og.boxscore_head("2026-04-30", "MIA-NYK")
check("a playoff game says so", html.unescape(meta(doc, "og:description")) == "Playoffs · Apr 30, 2026")
check("a home win's image is the home team", meta(doc, "og:image") == "https://nbn.today/og/team-nyk.png")
check("an October date is that autumn's season, April the one before", seen_seasons[:1] == ["26-27"] and "25-26" in seen_seasons)
for name, args in [("unknown game", ("2026-10-20", "ATL-BKN")), ("no game", ("2026-10-20", "")),
                   ("one team", ("2026-10-20", "BOS")), ("bad date", ("20-10-2026", "BOS-DET")),
                   ("no date", ("", "BOS-DET"))]:
    check(f"{name} → the shell's card", meta(og.boxscore_head(*args), "og:title") == "Box Scores — NBN")
og._games_on = lambda d: (_ for _ in ()).throw(OSError("disk"))
check("a read failure is a card, not an exception",
      meta(og.boxscore_head("2026-10-20", "BOS-DET"), "og:title") == "Box Scores — NBN")

# ── Season recaps ─────────────────────────────────────────────────────────────

og._team_season = lambda team, season: ({"SEASON": "25-26", "W": "58", "L": "24", "SEED": "East-2",
                                         "PLAYOFF_RESULT": "Champion"}
                                        if (team, season) == ("ORL", "25-26") else None)
og._season_leader = lambda team, season: "Paolo Banchero 27.1 PPG" if team == "ORL" else None

print("\nrecap")
doc = og.recap_head("orl", "25-26")
check("title names the season and team", meta(doc, "og:title") == "2025–26 Orlando Magic — Season Recap")
check("record, seed, result and leader", html.unescape(meta(doc, "og:description"))
      == "58–24 · East 2 seed · Won the championship. Led by Paolo Banchero 27.1 PPG.")
check("team card image", meta(doc, "og:image") == "https://nbn.today/og/team-orl.png")
check("canonical url, team upper-cased", meta(doc, "og:url") == "https://nbn.today/recap/?team=ORL&amp;season=25-26")
for name, args in [("unknown season", ("ORL", "19-20")), ("unknown team", ("XXX", "25-26")),
                   ("bad season", ("ORL", "2025")), ("nothing", ("", ""))]:
    check(f"{name} → the shell's card", meta(og.recap_head(*args), "og:title") == "Season Recap — NBN")

# ── NBNTV Classics ────────────────────────────────────────────────────────────

def po_row(player, slug, team, opp, day, rnd, game, us, them, pts):
    line = {"P": pts, "R": 8, "A": 11, "S": 0, "B": 1, "3PM": 9, "FGM": 28, "FGA": 40, "GMSC": 70.04}
    return {"player": player, "slug": slug, "team": team, "opp": opp, "date": day, "season": "20-21",
            "round": rnd, "game": game, "team_pts": us, "opp_pts": them, "line": line, "value": float(pts)}


ROWS = [po_row("Curry, Stephen", "curry-stephen", "GSW", "DEN", "2021-06-20", 2, 5, 140, 131, 80),
        po_row("Curry, Stephen", "curry-stephen", "GSW", "DEN", "2021-06-18", 2, 4, 101, 110, 20),
        po_row("Jokic, Nikola", "jokic-nikola", "DEN", "GSW", "2021-06-18", 2, 4, 110, 101, 41)]
og._playoff_rows = lambda season, team="", slug="": [
    r for r in ROWS if r["season"] == season and team in ("", r["team"]) and slug in ("", r["slug"])]
og._playoff_series = lambda season: [{
    "SEASON": "20-21", "ROUND": "2", "T1": "DEN", "T2": "GSW", "GAMES": "7", "AVG_MARGIN": "6.4",
    "T1_W": "4", "T2_W": "3", "WINNER": "DEN"}] if season == "20-21" else []
og._color = lambda team: {"GSW": "#1d428a"}.get(team, "#111827")

print("\nclassics")
doc = og.classics_head(game="2021-06-20_curry-stephen")
desc = html.unescape(meta(doc, "og:description"))
check("title is the player and points", meta(doc, "og:title") == "Stephen Curry, 80 points — NBNTV Classics")
check("score, round and game", desc.startswith("GSW 140, DEN 131 · 20-21 Conf Semis, Game 5 · Jun 20, 2021."))
check("stat line leaves out zeroes", "80 pts, 8 reb, 11 ast, 1 blk, 9 threes on 28-40 shooting" in desc)
check("team card and colour", meta(doc, "og:image") == "https://nbn.today/og/team-gsw.png"
      and '<meta name="theme-color" content="#1d428a">' in doc)
check("canonical url carries the team", meta(doc, "og:url")
      == "https://nbn.today/nbntv-classics/?game=2021-06-20_curry-stephen&amp;team=GSW")
doc = og.classics_head(series="20-21_GSW_DEN")
check("series, teams in either order", meta(doc, "og:title") == "Nuggets beat Warriors 4-3 — NBNTV Classics")
check("series names its best game", "Best game: Stephen Curry, 80 pts" in meta(doc, "og:description"))
doc = og.classics_head(run="20-21_curry-stephen")
check("run averages and how it ended", meta(doc, "og:description").startswith(
    "50.0 pts, 8.0 reb, 11.0 ast in 2 games for the Warriors. High of 80. Lost in the conf semis."))
for name, kw in [("no item", {}), ("unknown game", {"game": "2021-06-21_curry-stephen"}),
                 ("bad game key", {"game": "nope"}), ("impossible date", {"game": "2021-99-99_curry-stephen"}),
                 ("unknown series", {"series": "20-21_BOS_LAL"}), ("bad series key", {"series": "x"}),
                 ("unknown run", {"run": "20-21_nobody"}), ("bad run key", {"run": "x"})]:
    check(f"{name} → the shell's card", meta(og.classics_head(**kw), "og:title") == "NBN | NBNTV Classics")

# ── The URL helper ────────────────────────────────────────────────────────────

print("\nurl helper")
check("absolute passes through", og._abs_url("https://i.imgur.com/x.png") == "https://i.imgur.com/x.png")
check("site-relative gets the host", og._abs_url("/og/team-atl.png") == "https://nbn.today/og/team-atl.png")
check("bare filename rejected", og._abs_url("x.png") is None)
check("empty rejected", og._abs_url("") is None)
check("None rejected", og._abs_url(None) is None)

if FAILS:
    print(f"\n{len(FAILS)} check(s) failed:")
    for f in FAILS:
        print(f"  - {f}")
    sys.exit(1)
print("\nall checks passed")
