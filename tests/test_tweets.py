"""NBN Twitter — routers/tweets.py, the homepage card.

What's worth pinning:

  * **The shape is checked at the door.** A tweet over 280 characters, a
    handle Twitter wouldn't allow, or a team that doesn't exist is refused,
    because the card trusts what it reads.
  * **`teams` is a game or nothing.** One team alone can't be linked to a
    box score, so it is refused rather than half-linked.
  * **A tweet number is permanent**, and the list is newest first.
  * **?team= finds a team's tweets** whether it played in the game or owns
    the fan account.
  * **Members post as themselves or a made-up identity**, and who really
    posted is kept but never shown publicly, except to admin.
  * **A handle belongs to whoever used it first**: nobody else can post as
    the cast, as another member, or as someone's saved scoop account.
  * **A saved profile's picture is its owner's to set**, shows on every
    tweet posted under that profile, and goes when the profile does.
  * **Each stored tweet goes to Discord once**, as an embed, and the batch
    is saved even when Discord fails.
  * **A tweet has at most one picture**, made when it is posted: a card drawn
    from the API's own data, a box score screenshot, or a member's photo.
    A card that can't be drawn refuses the batch and leaves no file behind.
    Only the uploader can put a photo on a tweet, and the file goes with the
    tweet. The Discord post shows it.
  * **A tweet can reply to or quote another**, a stored one or an earlier
    one in its own batch ("t<n>"), never a later or missing one. The list
    carries who it answers and the quoted text, and so does Discord. A
    Community Note (`note`) rides under a batch tweet.
  * **?handle= is one account's history**, for the skill's read.
  * **A rumor costs NB¥200 and goes out as @NBNRumorMill**, never the
    leaker's own handle, in a random frame that reads as a sentence with any
    quote. No charge without a tweet, and no tweet without the NB¥. Nobody
    else can post as the Rumor Mill, and rumors don't count against the
    member tweet limit.
  * **A chart is a shape and a named series**, every number read from the
    API's data (tweet_charts.py). A series refuses a shape its data can't
    take, and `POST /api/tweets/charts/check` says so before posting.

The store is patched into memory, and endpoints are called directly, so
nothing touches tweets.json in NBS_DATA_DIR.

    venv/bin/python -m tests.test_tweets
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402
import routers.tweets as tw  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def invalid(name, **tweet):
    base = {"handle": "NBNStatMuse", "name": "StatMuse", "text": "hi"}
    try:
        tw.TweetBatch(date="2026-10-23", tweets=[base | tweet])
    except ValidationError:
        check(f"{name} is refused", True)
        return
    check(f"{name} is refused", False)


STORE = {"seq": 0, "items": []}
tw._load_store = lambda: STORE
tw._save_store = lambda store: None
tw.log_write = lambda info, msg: None
STATS = {"name": "bryn", "roles": ["stats"]}
SENT = []
tw.DISCORD_TWEETS_CHANNEL = "123"
tw.transport.configured = lambda ch: bool(ch)
tw.transport.send = lambda ch, payload, **kw: SENT.append(payload() if callable(payload) else payload)


def batch(date, *tweets):
    return tw.TweetBatch(date=date, tweets=list(tweets))


print("shape")
invalid("281 characters", text="x" * 281)
invalid("an empty tweet", text="")
invalid("a 16-character handle", handle="a" * 16)
invalid("a handle with a dot", handle="nbn.stats")
invalid("an unknown team in teams", teams=["DAL", "XXX"])
invalid("one team in teams", teams=["DAL"])
invalid("an unknown fan-account team", team="SEA")
invalid("negative likes", likes=-1)
try:
    tw.TweetBatch(date="10/23/2026", tweets=[{"handle": "a", "name": "a", "text": "a"}])
    check("a non-ISO date is refused", False)
except ValidationError:
    check("a non-ISO date is refused", True)

ok = tw.TweetIn(handle="@NBNStatMuse", name="StatMuse", text="hi", teams=["dal", "ind"], team="dal")
check("a leading @ is dropped", ok.handle == "NBNStatMuse")
check("teams are upper-cased", ok.teams == ["DAL", "IND"] and ok.team == "DAL")

print("post and list")
first = tw.post_tweets(batch("2026-10-22",
                             {"handle": "a", "name": "A", "text": "one", "teams": ["DAL", "IND"]},
                             {"handle": "b", "name": "B", "text": "two"}), STATS)
check("a batch gets consecutive numbers", [t["id"] for t in first] == [1, 2])
check("each tweet carries the batch's date", all(t["date"] == "2026-10-22" for t in first))
second = tw.post_tweets(batch("2026-10-23",
                              {"handle": "c", "name": "C", "text": "three", "team": "MIL"}), STATS)
check("numbering carries on", second[0]["id"] == 3)

listed = tw.list_tweets(limit=20, before=None, team=None, authorization=None)
check("newest first", [t["id"] for t in listed] == [3, 2, 1])
check("?limit= caps the list", [t["id"] for t in tw.list_tweets(limit=1, before=None, team=None, authorization=None)] == [3])
check("?before= pages back", [t["id"] for t in tw.list_tweets(limit=20, before=3, team=None, authorization=None)] == [2, 1])
check("?team= finds a team in the game", [t["id"] for t in tw.list_tweets(limit=20, before=None, team="ind", authorization=None)] == [1])
check("?team= finds a fan account's team", [t["id"] for t in tw.list_tweets(limit=20, before=None, team="MIL", authorization=None)] == [3])

print("delete")
tw.delete_tweet(3, STATS)
again = tw.post_tweets(batch("2026-10-23", {"handle": "d", "name": "D", "text": "four"}), STATS)
check("a deleted number is not reused", again[0]["id"] == 4)
try:
    tw.delete_tweet(99, STATS)
    check("deleting a missing tweet → 404", False)
except HTTPException as e:
    check("deleting a missing tweet → 404", e.status_code == 404)

print("discord")
check("every posted tweet went to Discord once", len(SENT) == 4)
e = SENT[0]["embeds"][0]
check("the embed carries the text", e["description"] == "one" and e["author"]["name"] == "A (@a)")
check("a tweet can't ping anyone", SENT[0]["allowed_mentions"] == {"parse": []})
from routers.discord import TEAM_COLORS  # noqa: E402
check("a fan account takes its team's colour", SENT[2]["embeds"][0]["color"] == TEAM_COLORS["MIL"])
player = tw._embed({"name": "Giannis", "handle": "Giannis_An34", "text": "w", "slug": "antetokounmpo-giannis",
                    "teams": ["IND", "MIL"], "team": None, "likes": 1200, "retweets": 3,
                    "created_at": "2026-10-23T00:00:00+00:00"})
check("a player's account shows his face", player["author"]["icon_url"].endswith("/api/players/antetokounmpo-giannis/headshot"))
check("the footer names the game", "IND @ MIL" in player["footer"]["text"] and "1,200" in player["footer"]["text"])
print("threads")
take = tw.post_tweets(batch("2026-10-24", {"handle": "TripPenimore", "name": "Trip", "text": "LOCK IT IN",
                                           "note": "He said this last week too."}), STATS)[0]
th = tw.post_tweets(batch("2026-10-24",
                          {"handle": "GaryOnTheBeat", "name": "Gary", "text": "no", "reply_to": take["id"]},
                          {"handle": "g", "name": "G", "text": "1/2"},
                          {"handle": "g", "name": "G", "text": "2/2", "reply_to": "t2", "quote_of": take["id"]}), STATS)
check("a reply names a stored tweet", th[0]["reply_to"] == take["id"])
check("t<n> becomes the batch tweet's number", th[2]["reply_to"] == th[1]["id"])
invalid("a reply to a later batch tweet", reply_to="t1")
invalid("a reply to t0", reply_to="t0")
invalid("a ref that isn't a number or t<n>", quote_of="x3")
try:
    tw.post_tweets(batch("2026-10-24", {"handle": "a", "name": "A", "text": "?", "reply_to": 999}), STATS)
    check("a reply to a missing tweet → 422", False)
except HTTPException as e:
    check("a reply to a missing tweet → 422", e.status_code == 422)
rows = {t["id"]: t for t in tw.list_tweets(limit=20, before=None, team=None, authorization=None)}
check("the list says who a reply answers", rows[th[0]["id"]]["reply_to_handle"] == "TripPenimore")
check("the list carries the quoted tweet", rows[th[2]["id"]]["quoted"]["text"] == "LOCK IT IN")
check("a note is kept", rows[take["id"]]["note"] == "He said this last week too.")
d = SENT[-1]["embeds"][0]["description"]
check("Discord shows the reply line and the quote", d.startswith("*Replying to @g*") and "> LOCK IT IN" in d)
check("Discord shows the note", "Readers added context" in SENT[-4]["embeds"][0]["description"])
check("?handle= is one account's posts", [t["id"] for t in tw.list_tweets(
    limit=20, before=None, team=None, handle="@garyonthebeat", authorization=None)] == [th[0]["id"]])
check("a deleted quoted tweet reads as gone", (tw.delete_tweet(take["id"], STATS) or True) and tw.list_tweets(
    limit=20, before=None, team=None, authorization=None)[0]["quoted"] is None)

tw.transport.send = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("down"))
n = len(STORE["items"])
tw.post_tweets(batch("2026-10-24", {"handle": "e", "name": "E", "text": "five"}), STATS)
check("Discord failing doesn't lose the tweet", len(STORE["items"]) == n + 1)
tw.DISCORD_TWEETS_CHANNEL = ""
tw.transport.send = lambda *a, **kw: SENT.append("x")
before = len(SENT)
tw.post_tweets(batch("2026-10-24", {"handle": "f", "name": "F", "text": "six"}), STATS)
check("no channel, no post", len(SENT) == before)

print("member tweets")
tw.DISCORD_TWEETS_CHANNEL = "123"
tw.transport.send = lambda ch, payload, **kw: SENT.append(payload() if callable(payload) else payload)
PROFILES = {"seq": 0, "items": []}
tw._load_profiles = lambda: PROFILES
tw._save_profiles = lambda store: None
tw.load_members = lambda: {"bryn": {}, "Mo Money": {}}
tw._member_team = lambda name: "MIL" if name == "bryn" else None
tw.league_today_str = lambda: "2026-10-28"
BRYN = {"name": "bryn", "roles": []}
MO = {"name": "Mo Money", "roles": []}
ADMIN = {"name": "boss", "roles": ["admin"]}


def refused(name, status, fn, *a):
    try:
        fn(*a)
    except HTTPException as e:
        check(name, e.status_code == status)
        return
    check(name, False)


mine = tw.post_member_tweet(tw.MemberTweet(text="hello"), BRYN)
check("as yourself: your name, handle and team", (mine["name"], mine["handle"], mine["team"]) == ("bryn", "bryn", "MIL"))
check("the poster never comes back", "poster" not in mine and "author" not in mine)
check("it went to Discord", SENT[-1]["embeds"][0]["description"] == "hello")
check("a member's handle drops what Twitter won't allow", tw._self_handle("Mo Money") == "MoMoney")

scoop = tw.post_member_tweet(tw.MemberTweet(text="sources: big trade", identity="anon",
                                            handle="ShamsOfNBN", name="Shams", save=True), MO)
check("a made-up identity posts under its own name", scoop["handle"] == "ShamsOfNBN" and scoop["team"] is None)
check("save keeps it as a profile", [p["handle"] for p in tw.my_profiles(MO)["profiles"]] == ["ShamsOfNBN"])
pid = tw.my_profiles(MO)["profiles"][0]["id"]
again = tw.post_member_tweet(tw.MemberTweet(text="more", identity="profile", profile_id=pid), MO)
check("a saved profile loads", again["handle"] == "ShamsOfNBN")
refused("someone else's profile is refused", 404, tw.post_member_tweet,
        tw.MemberTweet(text="x", identity="profile", profile_id=pid), BRYN)
refused("someone else's scoop handle is taken", 409, tw.post_member_tweet,
        tw.MemberTweet(text="x", identity="anon", handle="shamsofnbn", name="Fake"), BRYN)
refused("the cast's handles are taken", 409, tw.post_member_tweet,
        tw.MemberTweet(text="x", identity="anon", handle="a", name="Fake"), BRYN)
refused("another member's own handle is taken", 409, tw.post_member_tweet,
        tw.MemberTweet(text="x", identity="anon", handle="MoMoney", name="Mo"), BRYN)
refused("a made-up identity needs a handle", 422, tw.post_member_tweet,
        tw.MemberTweet(text="x", identity="anon", name="Nobody"), BRYN)
refused("a bad handle is refused", 422, tw.post_member_tweet,
        tw.MemberTweet(text="x", identity="anon", handle="has space", name="N"), BRYN)

listed = tw.list_tweets(limit=100, before=None, team=None, authorization=None)
check("the public list carries no poster", not any("poster" in t or "author" in t for t in listed))
check("admin can see who posted", tw.tweet_poster(scoop["id"], ADMIN)["poster"] == "Mo Money")
check("an official tweet names its account", tw.tweet_poster(1, ADMIN)["identity"] == "official")
tw._resolve_token = lambda h: MO if h == "Bearer mo" else None
marked = [t["id"] for t in tw.list_tweets(limit=100, before=None, team=None, authorization="Bearer mo") if t.get("mine")]
check("signed in, your own tweets are marked mine", marked == sorted([scoop["id"], again["id"]], reverse=True))

refused("deleting someone else's tweet is refused", 403, tw.delete_tweet, scoop["id"], BRYN)
tw.delete_tweet(again["id"], MO)
check("you can delete your own", all(t["id"] != again["id"] for t in STORE["items"]))
tw.delete_profile(pid, MO)
check("deleting a profile forgets it", tw.my_profiles(MO)["profiles"] == [])
refused("its handle stays taken by its tweets", 409, tw.post_member_tweet,
        tw.MemberTweet(text="x", identity="anon", handle="ShamsOfNBN", name="Fake"), BRYN)

print("profile pictures")
import asyncio, io, tempfile  # noqa: E401,E402
from PIL import Image  # noqa: E402
tw.TWEET_AVATARS_DIR = Path(tempfile.mkdtemp())


class Upload:
    def __init__(self, data, content_type="image/png"):
        self.data, self.content_type = data, content_type

    async def read(self, n=-1):
        return self.data[:n] if n >= 0 else self.data


def png(w, h):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(buf, "PNG")
    return buf.getvalue()


def upload(pid, up, who):
    return asyncio.run(tw.set_profile_avatar(pid, up, who))


tw.post_member_tweet(tw.MemberTweet(text="pic soon", identity="anon", handle="WojOfNBN", name="Woj", save=True), MO)
woj = next(p for p in tw.my_profiles(MO)["profiles"] if p["handle"] == "WojOfNBN")
check("a new profile has no picture", woj["avatar"] is None)
set1 = upload(woj["id"], Upload(png(800, 400)), MO)
key1 = set1["avatar"].rsplit("/", 1)[1]
with Image.open(tw.TWEET_AVATARS_DIR / key1) as im:
    check("the picture is cropped square and shrunk", im.size == (tw.AVATAR_PX, tw.AVATAR_PX))
check("my profiles show it", tw.my_profiles(MO)["profiles"][-1]["avatar"] == set1["avatar"])
listed = tw.list_tweets(limit=100, before=None, team=None, authorization=None)
check("an old tweet under the profile shows it", next(t for t in listed if t["handle"] == "WojOfNBN")["avatar"] == set1["avatar"])
check("other tweets don't", all("avatar" not in t for t in listed if t["handle"] != "WojOfNBN"))
newer = tw.post_member_tweet(tw.MemberTweet(text="with pic", identity="profile", profile_id=woj["id"]), MO)
check("a new tweet comes back with it", newer["avatar"] == set1["avatar"])
check("its Discord post shows it", SENT[-1]["embeds"][0]["author"]["icon_url"] == tw.SITE + set1["avatar"])
check("the picture is served", tw.get_profile_avatar(key1).status_code == 200)
refused("someone else's profile can't take a picture", 404, upload, woj["id"], Upload(png(10, 10)), BRYN)
refused("a non-image type is refused", 415, upload, woj["id"], Upload(b"x", "text/plain"), MO)
refused("garbage bytes are refused", 422, upload, woj["id"], Upload(b"not a png"), MO)
refused("an oversized file is refused", 413, upload, woj["id"], Upload(b"x" * (tw.AVATAR_MAX_BYTES + 1)), MO)
set2 = upload(woj["id"], Upload(png(64, 64)), MO)
check("a new picture gets a new URL", set2["avatar"] != set1["avatar"])
check("the old file is removed", not (tw.TWEET_AVATARS_DIR / key1).exists())
refused("a key that isn't one is 404", 404, tw.get_profile_avatar, "../tweets.json")
refused("removing someone else's picture is refused", 403, tw.delete_profile_avatar, woj["id"], BRYN)
check("removing it clears it", tw.delete_profile_avatar(woj["id"], MO)["avatar"] is None)
upload(woj["id"], Upload(png(64, 64)), MO)
key3 = tw.my_profiles(MO)["profiles"][-1]["avatar"].rsplit("/", 1)[1]
tw.delete_profile(woj["id"], MO)
check("forgetting the profile removes its picture", not (tw.TWEET_AVATARS_DIR / key3).exists())
check("and its tweets go back to no picture",
      all("avatar" not in t for t in tw.list_tweets(limit=100, before=None, team=None, authorization=None)))

print("pictures")
import routers.tweet_images as ti  # noqa: E402
ti.TWEET_IMAGES_DIR = Path(tempfile.mkdtemp())
UPLOADS = {}
tw._load_uploads = lambda: UPLOADS
tw._save_uploads = lambda store: None


def history(team, prices, start=1):
    return [{"date": f"2026-12-{start + i:02d}", "season": "26-27",
             "teams": {team: {"price": p, "w": 10, "l": 5}}} for i, p in enumerate(prices)]


HIST = history("TOR", [101.0, 103.5, 102.2, 99.4, 97.63])
img = ti.ticker_card("TOR", 14, "2026-12-05", HIST)
check("a ticker card is drawn at card size", img.size == (ti.CARD_W, ti.CARD_H))
try:
    ti.ticker_card("TOR", 14, "2026-12-06", HIST)
    check("no price on the tweet's day, no ticker card", False)
except ti.ImageError:
    check("no price on the tweet's day, no ticker card", True)
try:
    ti.ticker_card("TOR", 14, "2026-12-02", HIST)
    check("two days of history is too few to chart", False)
except ti.ImageError:
    check("two days of history is too few to chart", True)
check("axis ticks are round and cover the range",
      ti._ticks(97.6, 103.5) == (96.0, 104.0, 2.0) and ti._ticks(10, 10)[0] <= 10 <= ti._ticks(10, 10)[1])

LINE = {"player": "BANCHERO, PAOLO", "slug": "banchero-paolo", "pts": 43, "reb": 9, "ast": 5,
        "stl": 1, "blk": 0, "tpm": 3, "fgm": 15, "fga": 24, "min": 38}
GAMES = [{"away_team": "BOS", "home_team": "WAS", "away_score": 120, "home_score": 101,
          "away_players": [LINE], "home_players": []}]
check("a stat line card is drawn", ti.statline_card("banchero-paolo", "2026-11-24", ["BOS", "WAS"], GAMES).size
      == (ti.CARD_W, ti.CARD_H))
try:
    ti.statline_card("banchero-paolo", "2026-11-24", ["DAL", "IND"], GAMES)
    check("a player not in that game gets no card", False)
except ti.ImageError:
    check("a player not in that game gets no card", True)

invalid("a card and a media picture together", card={"kind": "ticker", "team": "TOR"},
        media={"kind": "headshot", "slug": "x"})
invalid("an unknown card kind", card={"kind": "pie", "team": "TOR"})
invalid("an unknown team on a card", card={"kind": "ticker", "team": "SEA"})
invalid("a ticker over 60 days", card={"kind": "ticker", "team": "TOR", "days": 61})
try:
    tw.TweetBatch(date="2026-12-05", tweets=[{"handle": "a", "name": "a", "text": "t",
                  "card": {"kind": "ticker", "team": "TOR"}}] * (tw.MAX_BATCH_IMAGES + 1))
    check(f"over {tw.MAX_BATCH_IMAGES} pictures in a batch is refused", False)
except ValidationError:
    check(f"over {tw.MAX_BATCH_IMAGES} pictures in a batch is refused", True)

import routers.fair_value as fv  # noqa: E402
fv.read_history = lambda season=None: HIST
import routers.boxscores as bx  # noqa: E402
bx.get_boxscores = lambda date, season=None: GAMES

print("charts")
import routers.tweet_charts as tc  # noqa: E402
SGA = {"player": "GILGEOUS-ALEXANDER, SHAI", "slug": "sga", "pts": 32, "reb": 5, "ast": 5,
       "stl": 2, "blk": 1, "tpm": 1, "fgm": 12, "fga": 22, "ftm": 7, "tov": 3, "min": 36}
LINE.update({"ftm": 10, "tov": 2})
GAMES[0]["home_players"] = [SGA]
CHART_HIST = history("TOR", [101.0, 103.5, 102.2, 99.4, 97.63])


def chart(card, teams=("BOS", "WAS"), slug=None):
    t = tw.TweetIn(handle="a", name="A", text="t", teams=list(teams), slug=slug, card={"kind": "chart", **card})
    return ti.chart_data(t, "2026-12-05", {"games": GAMES, "history": CHART_HIST})


def chart_refused(name, card, **kw):
    try:
        chart(card, **kw)
        check(name, False)
    except ti.ImageError:
        check(name, True)


d = chart({"series": "player.scoring", "shape": "donut", "slug": "banchero-paolo"})
check("a scoring donut splits his points into 2s, 3s and free throws",
      [p["value"] for p in d["points"]] == [24, 9, 10] and d["center"] == "43")
check("and is drawn", tc.draw(d).size == (tc.CARD_W, tc.CARD_H))
d = chart({"series": "player.scoring", "shape": "donut"}, slug="banchero-paolo")
check("a player series falls back to the tweet's own slug", d["slug"] == "banchero-paolo")
d = chart({"series": "game.teams", "shape": "compare"})
check("a game's team totals put away on the left", [s["team"] for s in d["sides"]] == ["BOS", "WAS"]
      and d["sides"][0]["vals"][0] == 120)
check("and are drawn", tc.draw(d).size == (tc.CARD_W, tc.CARD_H))
d = chart({"series": "players.compare", "shape": "compare", "slugs": ["banchero-paolo", "sga"]})
check("two players' lines in the game, side by side", [s["vals"][0] for s in d["sides"]] == [43, 32])
check("and are drawn", tc.draw(d).size == (tc.CARD_W, tc.CARD_H))
d = chart({"series": "team.price", "shape": "columns", "team": "TOR", "last": 10})
check("a price series is the team's fair value, today marked",
      [p["value"] for p in d["points"]] == [101.0, 103.5, 102.2, 99.4, 97.63] and d["points"][-1]["hi"])
check("and is drawn as columns", tc.draw(d).size == (tc.CARD_W, tc.CARD_H))
d = chart({"series": "team.scoring", "shape": "donut", "team": "WAS"})
check("a team's scoring split names who scored", [p["label"] for p in d["points"]] == ["Gilgeous-Alexander"])
chart_refused("a series refuses a shape its data can't take",
              {"series": "game.teams", "shape": "line"})
chart_refused("an unknown series is refused", {"series": "player.vibes", "shape": "line"})
chart_refused("a game series needs the tweet's game", {"series": "game.teams", "shape": "compare"}, teams=())
chart_refused("a player not in the game gets no scoring donut",
              {"series": "player.scoring", "shape": "donut", "slug": "nobody"})
chart_refused("a team not in the game gets no scoring split",
              {"series": "team.scoring", "shape": "donut", "team": "TOR"})
chart_refused("compare needs two different players",
              {"series": "players.compare", "shape": "compare", "slugs": ["sga", "sga"]})
chart_refused("no price that day, no price chart", {"series": "team.price", "shape": "line", "team": "BOS"})
invalid("a chart without a series", card={"kind": "chart", "shape": "line"})
invalid("an unknown chart shape", card={"kind": "chart", "series": "leaders", "shape": "pie"})
res = tw.check_charts(tw.ChartCheckBody(date="2026-12-05", tweets=[
    {"handle": "a", "name": "A", "text": "t", "teams": ["BOS", "WAS"],
     "card": {"kind": "chart", "series": "game.teams", "shape": "compare"}},
    {"handle": "b", "name": "B", "text": "no picture"},
    {"handle": "c", "name": "C", "text": "t", "card": {"kind": "chart", "series": "game.teams", "shape": "compare"}}]))
check("the chart check reports each chart by tweet number, without drawing",
      [(c["tweet"], c["ok"]) for c in res["charts"]] == [(1, True), (3, False)] and "teams" in res["charts"][1]["error"])
check("and lists every series", set(res["series"]) == set(tc.SERIES))
n_sent = len(SENT)
posted = tw.post_tweets(batch("2026-12-05",
                              {"handle": "NBNTicker", "name": "NBN Ticker", "text": "TOR ▼1.8%",
                               "card": {"kind": "ticker", "team": "tor"}},
                              {"handle": "x", "name": "X", "text": "no picture"}), STATS)
check("the card is stored as the tweet's image", ti.path_of(posted[0].get("image")) is not None)
check("the spec itself isn't stored", "card" not in posted[0] and "media" not in posted[0])
check("a tweet without one has none", "image" not in posted[1])
listed = tw.list_tweets(limit=100, before=None, team=None, authorization=None)
pub = next(t for t in listed if t["id"] == posted[0]["id"])
check("the list gives its URL", pub["image_url"] == f"/api/tweets/images/{posted[0]['image']}")
check("the picture is served", tw.get_tweet_image(posted[0]["image"]).status_code == 200)
check("its Discord post shows it", SENT[n_sent]["embeds"][0]["image"]["url"]
      == tw.SITE + pub["image_url"])
refused("a name that isn't one is 404", 404, tw.get_tweet_image, "../tweets.json")

files_before = set(ti.TWEET_IMAGES_DIR.iterdir())
refused("a card that can't be drawn refuses the batch", 422, tw.post_tweets, batch("2026-12-05",
        {"handle": "a", "name": "A", "text": "ok", "card": {"kind": "ticker", "team": "TOR"}},
        {"handle": "b", "name": "B", "text": "bad", "teams": ["DAL", "IND"],
         "card": {"kind": "statline", "slug": "banchero-paolo"}}), STATS)
check("and leaves no file behind", set(ti.TWEET_IMAGES_DIR.iterdir()) == files_before)

tw.delete_tweet(posted[0]["id"], STATS)
check("deleting the tweet deletes its picture", ti.path_of(posted[0]["image"]) is None)

PIX, OTHER = {"name": "Pix", "roles": []}, {"name": "Other", "roles": []}


def photo(up, who):
    return asyncio.run(tw.upload_tweet_image(up, who))


up = photo(Upload(png(3000, 1500)), PIX)
with Image.open(ti.path_of(up["image"])) as im:
    check("a photo is shrunk to fit", max(im.size) == ti.MAX_SIDE and im.format == "JPEG")
refused("someone else's photo can't go on your tweet", 404, tw.post_member_tweet,
        tw.MemberTweet(text="stolen", image=up["image"]), OTHER)
mine = tw.post_member_tweet(tw.MemberTweet(text="look", image=up["image"]), PIX)
check("your photo goes on your tweet", mine["image_url"] == up["image_url"])
check("and shows on Discord", SENT[-1]["embeds"][0]["image"]["url"] == tw.SITE + up["image_url"])
refused("a photo goes on one tweet only", 404, tw.post_member_tweet,
        tw.MemberTweet(text="again", image=up["image"]), PIX)
refused("a non-image photo is refused", 415, photo, Upload(b"x", "text/plain"), PIX)
refused("a garbage photo is refused", 422, photo, Upload(b"nope"), PIX)
old = photo(Upload(png(20, 20)), PIX)["image"]
UPLOADS[old]["at"] = "2026-01-01T00:00:00+00:00"
photo(Upload(png(20, 20)), PIX)
check("an upload unused for a day is deleted", old not in UPLOADS and ti.path_of(old) is None)
for _ in range(tw.MAX_PENDING_UPLOADS + 2):
    photo(Upload(png(20, 20)), OTHER)
check("a member holds at most a few unused uploads",
      sum(1 for u in UPLOADS.values() if u["owner"] == "Other") == tw.MAX_PENDING_UPLOADS)

for i in range(tw.MEMBER_DAILY_LIMIT - 1):
    tw.post_member_tweet(tw.MemberTweet(text=f"spam {i}"), BRYN)
refused(f"{tw.MEMBER_DAILY_LIMIT} a day, then 429", 429, tw.post_member_tweet, tw.MemberTweet(text="one more"), BRYN)

print("member replies")
r = tw.post_member_tweet(tw.MemberTweet(text="ratio", reply_to=th[0]["id"]), OTHER)
check("a member can reply", r["reply_to_handle"] == "GaryOnTheBeat")
refused("a member reply to a missing tweet → 404", 404, tw.post_member_tweet,
        tw.MemberTweet(text="?", quote_of=999), OTHER)

print("rumor mill")
import tempfile  # noqa: E402
import routers.wallet as wallet  # noqa: E402
_wtmp = Path(tempfile.mkdtemp(prefix="nbn-rumor-test-"))
wallet.LEDGER_FILE = _wtmp / "nbyen-ledger.jsonl"
wallet.BALANCES_FILE = _wtmp / "member-balances.json"
wallet.credit("Rich", 300, "start", "test")
RICH = {"name": "Rich", "roles": []}

longest = max(f.format(source=s, Source=s, q="x" * tw.RUMOR_MAX)
              for f in tw.RUMOR_FRAMES for s in tw.RUMOR_SOURCES)
check("every frame and source fits a full-length rumor in 280", len(longest) <= 280)
check("every frame quotes the rumor whole", all(f.count("{q}") == 1 and '"{q}"' in f for f in tw.RUMOR_FRAMES))
check("the leaker's quotes are folded in", tw.rumor_quote(' "He wants out  of  "Milwaukee"" ') == "He wants out of 'Milwaukee")

before = len(SENT)
r = tw.post_rumor(tw.RumorIn(text="MIL is shopping their 2028 first"), RICH)
check("a rumor posts as the Rumor Mill", r["handle"] == "NBNRumorMill" and r["name"] == "NBN Rumor Mill")
check("the rumor is quoted in the tweet", '"MIL is shopping their 2028 first"' in r["text"])
check("it costs NB¥200", wallet.balance("Rich") == 100)
check("the leaker sees it as theirs", r.get("mine") is True)
check("it goes to Discord", len(SENT) == before + 1)
pub = next(t for t in tw.list_tweets(limit=100, before=None, team=None, authorization=None) if t["id"] == r["id"])
check("the public list never names the leaker", "poster" not in pub and "Rich" not in str(pub))
check("admin can see who leaked it", tw.tweet_poster(r["id"], {})["poster"] == "Rich")

n_items = len(STORE["items"])
refused("a rumor without the NB¥ is a 402", 402, tw.post_rumor, tw.RumorIn(text="again"), RICH)
check("and nothing posts", len(STORE["items"]) == n_items and wallet.balance("Rich") == 100)
refused("an empty rumor is a 422", 422, tw.post_rumor, tw.RumorIn(text='  ""  '), RICH)
refused("nobody else can post as the Rumor Mill", 409, tw.post_member_tweet,
        tw.MemberTweet(text="fake", identity="anon", handle="nbnrumormill", name="Rumor Mill"), OTHER)

wallet.credit("Rich", 1000, "start", "test")
for i in range(tw.MEMBER_DAILY_LIMIT - 1):
    tw.post_member_tweet(tw.MemberTweet(text=f"own {i}"), RICH)
check("a rumor doesn't count against the member tweet limit",
      tw.post_member_tweet(tw.MemberTweet(text="last one"), RICH)["handle"] != "NBNRumorMill")

_save = tw._save_store
def _boom(store):
    raise OSError("disk full")
tw._save_store = _boom
try:
    tw.post_rumor(tw.RumorIn(text="this one fails"), RICH)
except OSError:
    pass
tw._save_store = _save
check("a rumor that fails to save is refunded", wallet.balance("Rich") == 1100
      and [r["kind"] for r in wallet.read_ledger()][-2:] == ["rumor", "rumor_refund"])

if FAILS:
    print(f"\n{len(FAILS)} failed")
    sys.exit(1)
print("\nall passed")
