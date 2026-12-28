"""Regression tests for routers/tonight.py and routers/tonight_card.py — the
homepage's "Tonight" graphic and the 11am #leaguetalk card.

What must keep being true:

  * the featured game is a stream game when there is one (the earliest), else
    the best win% + playoff stakes, ties to the earlier tip;
  * a star is the best mean Game Score over his last 5 games *for this team*,
    needs 3 of them, and is someone on the roster today;
  * storylines say only what the box scores support (series, streaks of 3+,
    odds between 25% and 75%);
  * last night is the newest earlier date with box scores, ranked by Game Score;
  * the card renders at 1200x675 with no headshots and no logos at all, in
    every look, holidays and full slates included;
  * the looks rotate: all five in every five game nights, never one
    back within three nights;
  * the tape marks the better side, and nobody when level or before a game;
  * a holiday is greeted on the card and in the message, from the one answer,
    and a missing picture never stops the card;
  * a date is posted at most once, and a day with no games posts nothing.

    venv/bin/python -m tests.test_tonight
"""
from __future__ import annotations

import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image  # noqa: E402

from routers import game_highs as gh  # noqa: E402
from routers import tonight as T  # noqa: E402
from routers import tonight_card as C  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def g(player, team, opp, date, P=10, R=5, A=5, home=True, tp=110, op=100, season="26-27"):
    return {"PLAYER": player, "TEAM": team, "OPP": opp if home else "@" + opp, "DATE": date,
            "SEASON": season, "gametype": "REG",
            "M": 36, "P": P, "R": R, "A": A, "S": 1, "B": 0, "TO": 2, "PF": 2,
            "FGM": P // 2, "FGA": P, "3PM": 0, "3PA": 0, "FTM": 0, "FTA": 0, "OR": 1, "DR": R - 1,
            "WL": "W" if tp > op else "L", "TEAM_PTS": tp, "OPP_TEAM_PTS": op}


# AAA beats BBB three times running; HOT is AAA's star; TRADED had big games
# for CCC before joining AAA, and only two for AAA.
GAMES = []
for i, d in enumerate(["2026-11-01", "2026-11-03", "2026-11-05", "2026-11-07"]):
    GAMES += [
        g("HOT, ONE", "AAA", "BBB", d, P=30 + i),
        g("ROLE, TWO", "AAA", "BBB", d, P=12),
        g("OTHER, SIDE", "BBB", "AAA", d, P=15, home=False, tp=100, op=110),
    ]
GAMES[-3:] = [
    g("HOT, ONE", "AAA", "BBB", "2026-11-07", P=33, tp=99, op=104),
    g("ROLE, TWO", "AAA", "BBB", "2026-11-07", P=12, tp=99, op=104),
    g("OTHER, SIDE", "BBB", "AAA", "2026-11-07", P=15, home=False, tp=104, op=99),
]
for d in ["2026-10-25", "2026-10-27", "2026-10-29"]:
    GAMES.append(g("TRADED, GUY", "CCC", "DDD", d, P=50))
for d in ["2026-11-03", "2026-11-05"]:
    GAMES.append(g("TRADED, GUY", "AAA", "BBB", d, P=40))
GAMES.append(g("LATE, GAME", "AAA", "BBB", "2026-11-11", P=60))   # the day itself
index = gh.GameIndex(iter(GAMES))

print("results, records, streaks, series")
res = T.season_results(index, "26-27", before="2026-11-11")
recs = T.records(res)
check("the day itself is not a result", all(r["date"] < "2026-11-11" for r in res))
check("records count both sides", recs["AAA"] == [3, 1] and recs["BBB"] == [1, 3])
check("a streak is the current run", T.streak(res, "BBB") == ("W", 1) and T.streak(res, "AAA") == ("L", 1))
check("season series", T.series(res, "AAA", "BBB") == (3, 1))

print("\nhot hand")
roster = {"hot-one", "role-two", "traded-guy"}
star = T.hot_hand(index, "26-27", "AAA", roster, "2026-11-11")
check("best mean Game Score wins", star and star["slug"] == "hot-one")
check("last-5 line is per game", star["last5"]["gp"] == 4 and star["last5"]["pts"] == round((30 + 31 + 32 + 33) / 4, 1))
check("games for another team don't count (2 for AAA < 3)",
      T.hot_hand(index, "26-27", "AAA", {"traded-guy"}, "2026-11-11") is None)
check("only today's roster is considered", T.hot_hand(index, "26-27", "AAA", {"role-two"}, "2026-11-11")["slug"] == "role-two")
check("the day itself doesn't count", T.hot_hand(index, "26-27", "AAA", {"late-game"}, "2026-11-11") is None)
check("only the last 5 games", T.hot_hand(index, "26-27", "AAA", roster, "2026-11-11", n=2)["last5"]["pts"] == 32.5)
ovr = T.ovr_star({"players": [{"slug": "a", "name": "A, A", "ovr": 80}, None, {"slug": "b", "name": "B, B", "ovr": 88}]})
check("OVR fallback picks the top rating", ovr["slug"] == "b" and ovr["basis"] == "ovr" and ovr["last5"] is None)
check("no five, no star", T.ovr_star({}) is None)

print("\nfeatured game")
SLATE = [
    {"id": "1", "away_team": "CCC", "home_team": "DDD", "time_et": "7:00p"},
    {"id": "2", "away_team": "AAA", "home_team": "BBB", "time_et": "8:00p"},
    {"id": "3", "away_team": "EEE", "home_team": "FFF", "time_et": "9:00p", "stream": True},
    {"id": "4", "away_team": "GGG", "home_team": "HHH", "time_et": "7:30p", "stream": True},
]
check("a stream game wins, the earliest tip", T.pick_featured(SLATE, recs, {})["id"] == "4")
plain = [dict(x, stream=False) for x in SLATE]
check("otherwise the best records", T.pick_featured(plain, {"AAA": [9, 1], "BBB": [8, 2]}, {})["id"] == "2")
odds = {"CCC": 0.5, "DDD": 0.5}
check("bubble stakes count", T.pick_featured(plain, {}, odds)["id"] == "1")
check("ties go to the earlier tip", T.pick_featured(plain, {}, {})["id"] == "1")
check("no games, no featured", T.pick_featured([], {}, {}) is None)

print("\nstorylines")
st = {"AAA": {"name": "One Hot", "last5": {"gp": 4, "pts": 31.5}}, "BBB": None}
lines = T.storylines({"away_team": "AAA", "home_team": "BBB", "stream": True, "streamer": "Kamal"},
                     res, {"AAA": 0.9, "BBB": 0.4}, st)
check("the stream comes first", lines[0] == "Live on Twitch, streamed by Kamal")
check("season series", "AAA lead the season series 3–1" in lines)
check("no streak line under 3", not any("straight" in s for s in lines))
check("the star's last 5", "Hot: 31.5 PPG over his last 4" in lines)
check("odds only when uncertain", "BBB playoff odds: 40%" in lines and not any(s.startswith("AAA playoff") for s in lines))
check("names read like the site", T.display_name("BARRETT, RJ") == "RJ Barrett"
      and T.last_name("Shai Gilgeous-Alexander") == "Gilgeous-Alexander"
      and T.last_name("Jaren Jackson Jr.") == "Jackson")

print("\nlast night")
ln = T.last_night(index, "2026-11-11", lambda raw, slug: slug)
check("the newest earlier date with box scores", ln["date"] == "2026-11-07")
check("ranked by Game Score", [x["slug"] for x in ln["top"]] == ["hot-one", "other-side", "role-two"])
check("nothing in the lookback is None", T.last_night(index, "2027-03-01", lambda r, s: s) is None)

print("\nthe night's look")
from datetime import date as _d, timedelta as _td  # noqa: E402
nights = [(_d(2026, 10, 20) + _td(days=i)).isoformat() for i in range(170) if i % 7 != 3]
for season in ("24-25", "25-26", "26-27", "27-28"):
    seq = [T.look_for(season, d, nights) for d in nights]
    check(f"{season}: every five nights use all five looks",
          all(set(seq[i:i + 5]) == set(T.LOOKS) for i in range(0, len(seq) - 4, 5)))
    check(f"{season}: two other nights before a look returns", all(len(set(seq[i:i + 3])) == 3 for i in range(len(seq) - 2)))
check("the order isn't the same every week", len({tuple(seq[i:i + 5]) for i in range(0, 145, 5)}) > 10)
check("later dates don't move tonight", T.look_for("26-27", nights[40], nights) == T.look_for("26-27", nights[40], nights[:41]))
check("a season with no dates still answers", T.look_for("26-27", "2026-11-11", []) in T.LOOKS)

print("\ntale of the tape")
rows = {r["label"]: r for r in T.tape(res, recs, "AAA", "BBB")}
check("the better record is lit", rows["Record"] == {"label": "Record", "away": "3–1", "home": "1–3", "best": "away"})
check("allowing fewer is better", rows["Allowed"]["best"] == "away" and float(rows["Allowed"]["away"]) < float(rows["Allowed"]["home"]))
check("a win streak beats a losing one", rows["Streak"]["home"] == "Won 1" and rows["Streak"]["best"] == "home")
check("no games yet, nobody lit", all(r["best"] is None for r in T.tape([], {}, "AAA", "BBB")))
check("cities", [T.city(t) for t in ("CLE", "POR", "LAL", "LAC", "GSW", "PHI")]
      == ["Cleveland", "Portland", "LA Lakers", "LA Clippers", "Golden State", "Philadelphia"])
real = [{"date": "2026-11-01", "home": h_, "away": a_, "home_pts": 110, "away_pts": 100}
        for h_, a_ in (("BOS", "CLE"), ("BOS", "MIA"), ("CLE", "MIA"), ("DEN", "LAL"))]
place = T.seeds(real, T.records(real))
check("places are per conference", place["BOS"] == (1, "East") and place["CLE"] == (2, "East") and place["DEN"] == (1, "West"))
check("ordinals", [T._ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13)] == ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th"])

print("\nthe card")
DATA = {
    "date": "2026-11-11", "season": "26-27", "count": 3, "featured": "4",
    "theme": {"away": {"primary": "#000000", "accent": "#FFFFFF"}, "home": {"primary": "#CE1141"}},
    "games": [
        {"id": "4", "away": "BKN", "home": "CHI", "time_et": "7:30p", "stream": True, "featured": True,
         "records": {"away": "1–0", "home": "0–1"},
         "stars": {"away": {"slug": "x", "name": "Zed Ex", "last5": {"gp": 5, "pts": 30, "reb": 5, "ast": 5}},
                   "home": None},
         "storylines": ["Live on Twitch", "BKN lead the season series 1–0"]},
        {"id": "1", "away": "UTA", "home": "SAS", "time_et": "9:00p", "featured": False,
         "records": {}, "stars": {}, "storylines": []},
        {"id": "2", "away": "ATL", "home": "BOS", "time_et": "", "featured": False,
         "records": {}, "stars": {}, "storylines": []},
    ],
}
png = C.render(DATA, headshot=lambda s: None, logo=lambda t: None)
img = Image.open(io.BytesIO(png))
check("renders 1200x675 with no headshots or logos", img.size == (1200, 675))
red = Image.new("RGB", (160, 160), (200, 0, 0))
logo = Image.new("RGBA", (300, 200), (0, 0, 0, 0))
logo.paste((10, 10, 10, 255), (60, 40, 240, 160))
cut = Image.new("RGBA", (300, 300), (200, 30, 30, 255))
check("a cut-out renders", Image.open(io.BytesIO(C.render(DATA, headshot=lambda s: cut, logo=lambda t: None))).size == (1200, 675))
FULL = {"city": {"away": "Brooklyn", "home": "Chicago"}, "place": {"away": "5th in the East", "home": ""},
        "tape": T.tape([], {}, "BKN", "CHI"), "line": {"fav": "BKN", "spread": 2.5, "p_home": 0.41}, "streamer": "That1gal"}
from routers import holidays as HD  # noqa: E402
bare_sizes, full_sizes = [], []
for look in T.LOOKS:
    d = {**DATA, "look": look}
    bare_sizes.append(Image.open(io.BytesIO(C.render(d, headshot=lambda s: None, logo=lambda t: None, mark=lambda t: None,
                                                    art=lambda n: None, colors={}))).size)
    d = {**d, "holiday": HD.holiday("2026-12-25"),
         "games": [{**DATA["games"][0], **FULL}] + [dict(DATA["games"][1], id=str(i)) for i in range(14)]}
    full_sizes.append(Image.open(io.BytesIO(C.render(d, headshot=lambda s: cut, logo=lambda t: cut, mark=lambda t: cut,
                                                    art=lambda n: cut, colors={}))).size)
check("every look renders with nothing to draw from", set(bare_sizes) == {(1200, 675)})
check("every look renders a holiday, a streamer and 15 games", set(full_sizes) == {(1200, 675)})
check("every look has a drawer", set(T.LOOKS) - {"sticker"} == set(__import__("routers.tonight_looks", fromlist=["DRAW"]).DRAW))
png2 = C.render(DATA, headshot=lambda s: red, logo=lambda t: logo)
check("renders with images", Image.open(io.BytesIO(png2)).size == (1200, 675))
check("a near-black logo is dark", C._is_dark(logo.crop(logo.getchannel("A").getbbox())))
check("the hash names the answer", C.card_hash(DATA) == C.card_hash(dict(DATA))
      and C.card_hash(DATA) != C.card_hash({**DATA, "count": 4}))

with tempfile.TemporaryDirectory() as tmp:
    logos = Path(tmp) / "logos"
    logos.mkdir()
    Image.new("RGBA", (10, 10), (0, 0, 0, 255)).save(logos / "logo-uta.png")
    Image.new("RGBA", (10, 10), (255, 255, 255, 255)).save(logos / "logo-uta-dark.png")
    Image.new("RGBA", (10, 10), (200, 0, 0, 255)).save(logos / "logo-chi.png")
    orig_site = C.SITE_DIR
    C.SITE_DIR = Path(tmp)
    try:
        check("a team's dark-background logo is preferred", C.default_logo("UTA").getpixel((0, 0))[:3] == (255, 255, 255))
        check("otherwise the usual logo", C.default_logo("CHI").getpixel((0, 0))[:3] == (200, 0, 0))
        check("no logo file is None", C.default_logo("BOS") is None)
    finally:
        C.SITE_DIR = orig_site

print("\nholidays")
from routers import holidays as HD  # noqa: E402
key = lambda d: (HD.holiday(d) or {}).get("key")  # noqa: E731
check("fixed dates", [key(d) for d in ("2026-10-31", "2026-12-24", "2026-12-25", "2026-12-31", "2027-01-01",
                                       "2027-02-14", "2027-03-17")]
      == ["halloween", "christmas-eve", "christmas", "new-years-eve", "new-year", "valentines", "st-patricks"])
check("Thanksgiving is the 4th Thursday", key("2026-11-26") == "thanksgiving" and key("2023-11-23") == "thanksgiving"
      and key("2023-11-30") is None)
check("MLK Day is the 3rd Monday", key("2027-01-18") == "mlk" and key("2024-01-15") == "mlk" and key("2027-01-25") is None)
check("Easter", [HD.easter(y).isoformat() for y in (2024, 2025, 2026, 2027, 2038)]
      == ["2024-03-31", "2025-04-20", "2026-04-05", "2027-03-28", "2038-04-25"] and key("2027-03-28") == "easter")
check("an ordinary day is None", HD.holiday("2026-12-28") is None)
NY = {**DATA, "date": "2027-01-01", "holiday": HD.holiday("2027-01-01")}
no_img = {"headshot": lambda s: None, "logo": lambda t: None, "colors": {}}
bare = C.render(NY, art=lambda n: None, **no_img)
drawn = C.render(NY, art=lambda n: Image.new("RGBA", (64, 64), (255, 0, 0, 255)), **no_img)
check("the card renders with and without the art", bare != drawn
      and all(Image.open(io.BytesIO(p)).size == (1200, 675) for p in (bare, drawn)))
check("every holiday's card renders", all(
    C.render({**DATA, "holiday": h}, art=lambda n: None, **no_img)
    for h in [*HD.FIXED.values(), HD.MLK, HD.THANKSGIVING, HD.EASTER]))
check("the message opens with the greeting", C.build_post(NY)["content"].startswith(
    "\U0001F386 **Happy New Year!** 3 games tonight"))
check("MLK Day has no exclamation mark", "**Honoring Dr. King** 3 games" in
      C.build_post({**DATA, "holiday": HD.MLK})["content"])

print("\nthe post")
post = C.build_post(DATA)
check("one line, no pings", post["content"].startswith("\U0001F3C0 **3 games tonight**")
      and post["allowed_mentions"] == {"parse": []})
check("image is the card for that date and answer",
      post["embeds"][0]["image"]["url"].endswith(f"card.png?date=2026-11-11&v={C.card_hash(DATA)}"))
check("featured game and storylines in the embed",
      "BKN @ CHI" in post["embeds"][0]["description"] and "season series" in post["embeds"][0]["description"]
      and "Live on Twitch" not in post["embeds"][0]["description"])
check("embed colour is the home team's", post["embeds"][0]["color"] == 0xCE1141)
check("a stream game names its streamer", "streamed by Kamal" in C.build_post(
    {**DATA, "games": [{**DATA["games"][0], "streamer": "Kamal"}] + DATA["games"][1:]})["embeds"][0]["description"])
check("no streamer, just the stream", "\U0001F534 stream" in post["embeds"][0]["description"])

sent = []


class FakeTransport:
    @staticmethod
    def configured(ch): return True
    @staticmethod
    def send(ch, payload, **kw): sent.append(payload); return True
    @staticmethod
    def flush(t=30): return True


with tempfile.TemporaryDirectory() as tmp:
    import routers.discord_transport as real_transport
    orig = (C.POSTED_FILE, C.CARD_DIR, C.tonight, C._leaguetalk_channel, C.render,
            real_transport.configured, real_transport.send, real_transport.flush)
    C.POSTED_FILE = Path(tmp) / "posted.json"
    C.CARD_DIR = Path(tmp) / "cards"
    C._leaguetalk_channel = lambda: "123"
    C.render = lambda data: b"png"
    real_transport.configured, real_transport.send, real_transport.flush = (
        FakeTransport.configured, FakeTransport.send, FakeTransport.flush)
    try:
        C.tonight = lambda day=None: DATA
        first = C.post_tonight()
        second = C.post_tonight()
        check("posts once", first["posted"] and len(sent) == 1)
        check("a second run the same date posts nothing", not second["posted"]
              and second["reason"] == "already posted" and len(sent) == 1)
        check("the card is drawn before posting", any(Path(tmp, "cards").glob("2026-11-11-*.png")))
        dry = C.post_tonight(dry_run=True)
        check("a dry run returns the payload and sends nothing", dry["payload"] and len(sent) == 1)
        C.tonight = lambda day=None: {**DATA, "date": "2026-11-12", "games": [], "count": 0}
        check("no games, no post", C.post_tonight()["reason"] == "no games" and len(sent) == 1)
    finally:
        (C.POSTED_FILE, C.CARD_DIR, C.tonight, C._leaguetalk_channel, C.render,
         real_transport.configured, real_transport.send, real_transport.flush) = orig

print("\nthe line")
from routers import playoff_odds as PO  # noqa: E402
ln = PO.game_line("HHH", "AAA", {"HHH": 4.2, "AAA": 0.0})
check("home favoured gives the home team as fav", ln["fav"] == "HHH")
check("spread is home - away + home edge, to the half point", ln["spread"] == 6.0)
check("p_home is over a half for the favourite", ln["p_home"] > 0.5)
ln = PO.game_line("HHH", "AAA", {"HHH": 0.0, "AAA": 6.0})
check("an away favourite is the fav", ln["fav"] == "AAA" and ln["spread"] == 4.0 and ln["p_home"] < 0.5)
ln = PO.game_line("HHH", "AAA", {"HHH": -2.1, "AAA": 0.0})
check("under a quarter point is a pick'em, no fav", ln["fav"] is None and ln["spread"] == 0)
check("an unrated team counts as average", PO.game_line("HHH", "ZZZ", {"HHH": 0.0})["spread"] == PO.HOME_EDGE)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED")
    sys.exit(1)
print("all checks passed")
