"""`routers/schedule.py` — the league game schedule.

The schedule is seeded once from the real NBA schedule and hand-edited
thereafter, which is the whole reason these endpoints exist: NBN's in-season cup
does not follow the NBA's, so the 60 group games the seed carries are the
league's to reassign. That makes the edit paths, not the read path, the thing
worth pinning:

- **A team cannot play twice on one date.** This is the only structural rule the
  file has, and it is what would let a submitted box score be checked against a
  real fixture later. It has to survive a *move*, not just an insert — a PATCH
  that walks a game onto a date where one of its teams is already playing is the
  same error arriving by a different door.
- **...but a game must not conflict with itself.** The obvious implementation of
  the rule above rejects every PATCH that leaves the date alone, because the
  game is already on that date playing those teams. Retiming a game is the
  common edit; it must not need an override.
- **An id addresses a game without naming its season.** Seasons live in separate
  files, and a caller holding an id from a list should not have to know which
  one it came out of.
- **Editing never disturbs the rest of the file.** Seeded rows carry a
  `source_id` back to Basketball-Reference; a nearby edit must leave it alone,
  and the file has to stay in date/time order so its diffs stay readable.
- **A streamer can only ever claim under their own name.** Neither the claim
  nor the release takes a member argument — the claim identifies its own
  holder — which is the entire reason the role is safe to hand out without
  board standing. Dropping *someone else's* is board-gated; dropping your own
  is not gated at all, since a revoked streamer would otherwise be stranded on
  a game they can no longer reach.
- **One streamer per game.** A second claimant is a 409 naming who holds it,
  not a silent join, and re-claiming a game you already hold is not an error.
- **Only an admin writes someone else's name.** Assigning a game or a whole
  day replaces any claim, but only to a member who could have claimed it
  themselves, and not even `bod` can do it.
- **The stream flag is independent of the streamer claim.** `stream` carries
  no name and no holder — anyone with the `streamer` role can mark or unmark
  it on any game, whether or not that game has a claimed streamer.

Writes go to a temp directory; nothing here touches live data.

    venv/bin/python -m tests.test_schedule
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.auth as auth  # noqa: E402
import routers.schedule as sched  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


# ── in-memory world ───────────────────────────────────────────────────────────

BOD_TOKEN  = "b" * 64
PLAIN_TOKEN = "n" * 64
STREAM_TOKEN  = "s" * 64
STREAM2_TOKEN = "t" * 64
ADMIN_TOKEN   = "a" * 64
MEMBERS = {
    "Boss":    {"token": BOD_TOKEN,     "roles": ["bod"],      "tenures": []},
    "Nobody":  {"token": PLAIN_TOKEN,   "roles": [],           "tenures": []},
    "Streamy": {"token": STREAM_TOKEN,  "roles": ["streamer"], "tenures": []},
    "Costream": {"token": STREAM2_TOKEN, "roles": ["streamer"], "tenures": []},
    "Root":    {"token": ADMIN_TOKEN,   "roles": ["admin"],    "tenures": []},
}
auth.load_members = lambda: MEMBERS

TMP = Path(tempfile.mkdtemp(prefix="nbn-schedule-test-"))
sched.DATA_DIR = TMP
sched._current_league_year = lambda: "26-27"
sched.log_write = lambda info, msg: None

app = FastAPI()
app.include_router(sched.router)
c = TestClient(app)

BOD    = {"Authorization": "Bearer " + BOD_TOKEN}
PLAIN  = {"Authorization": "Bearer " + PLAIN_TOKEN}
STREAM  = {"Authorization": "Bearer " + STREAM_TOKEN}
STREAM2 = {"Authorization": "Bearer " + STREAM2_TOKEN}
ADMIN   = {"Authorization": "Bearer " + ADMIN_TOKEN}


def seed(season, games, source="test"):
    (TMP / f"schedule-{season}.json").write_text(json.dumps(
        {"season": season, "source": source, "games": games}, indent=2))


def g(gid, date, away, home, time_et="7:00p", source_id=""):
    return {"id": gid, "date": date, "time_et": time_et, "away_team": away,
            "home_team": home, "arena": "", "note": "", "source_id": source_id}


seed("26-27", [
    g("aaa", "2026-10-20", "BOS", "DET", "3:00p", source_id="202610200DET"),
    g("bbb", "2026-10-20", "PHI", "NYK", "7:00p", source_id="202610200NYK"),
    g("ccc", "2026-10-22", "LAL", "GSW", "10:00p", source_id="202610220GSW"),
])
seed("25-26", [g("old", "2025-12-25", "MIA", "BOS", "2:30p")])


def games(season=None):
    q = f"?season={season}" if season else ""
    return c.get("/api/schedule" + q).json()["games"]


def ids(season=None):
    return [x["id"] for x in games(season)]


# ── reading ───────────────────────────────────────────────────────────────────

print("reading")
body = c.get("/api/schedule").json()
check("defaults to the current season", body["season"] == "26-27")
check("carries the seed's provenance", body["source"] == "test")
check("count matches the games", body["count"] == len(body["games"]) == 3)
check("another season is reachable by name", len(games("25-26")) == 1)
check("a season with no file reads as empty, not 404",
      c.get("/api/schedule?season=30-31").json()["games"] == [])
check("a nonsense season is a 422", c.get("/api/schedule?season=2026").status_code == 422)

check("team filter catches home and away",
      {x["id"] for x in c.get("/api/schedule?team=DET").json()["games"]} == {"aaa"})
check("team filter is case-insensitive",
      len(c.get("/api/schedule?team=det").json()["games"]) == 1)
check("unknown team is a 422", c.get("/api/schedule?team=XXX").status_code == 422)
check("from is inclusive",
      {x["id"] for x in c.get("/api/schedule?from=2026-10-22").json()["games"]} == {"ccc"})
check("to is inclusive",
      {x["id"] for x in c.get("/api/schedule?to=2026-10-20").json()["games"]} == {"aaa", "bbb"})

seasons = {s["season"]: s["games"] for s in c.get("/api/schedule/seasons").json()}
check("seasons lists every file with a count", seasons == {"25-26": 1, "26-27": 3})

# ── auth ──────────────────────────────────────────────────────────────────────

print("auth")
NEW = {"date": "2026-11-01", "away_team": "MIA", "home_team": "ORL"}
check("reading needs no token", c.get("/api/schedule").status_code == 200)
check("a member without bod cannot add", c.post("/api/schedule", json=NEW, headers=PLAIN).status_code == 403)
check("no token at all cannot add", c.post("/api/schedule", json=NEW).status_code in (401, 403))
check("nothing was written", len(games()) == 3)

# ── adding ────────────────────────────────────────────────────────────────────

print("adding")
r = c.post("/api/schedule", json=NEW, headers=BOD)
check("bod can add", r.status_code == 200)
added = r.json()
check("a hand-added game gets an id", bool(added["id"]) and added["id"] not in ("aaa", "bbb", "ccc"))
check("and no source_id, since it came from nobody", added["source_id"] == "")
check("it is in the file", added["id"] in ids())

check("24h time is normalized to the NBA's spelling",
      c.post("/api/schedule", json={"date": "2026-11-02", "away_team": "UTA",
                                    "home_team": "POR", "time_et": "19:30"},
             headers=BOD).json()["time_et"] == "7:30p")
check("'7:00PM' normalizes too",
      c.post("/api/schedule", json={"date": "2026-11-03", "away_team": "UTA",
                                    "home_team": "SAC", "time_et": "7:00PM"},
             headers=BOD).json()["time_et"] == "7:00p")
check("midnight-hour maths does not wrap 12:30p to 12:30a",
      c.post("/api/schedule", json={"date": "2026-11-04", "away_team": "UTA",
                                    "home_team": "PHX", "time_et": "12:30"},
             headers=BOD).json()["time_et"] == "12:30p")
check("garbage time is a 422",
      c.post("/api/schedule", json={"date": "2026-11-05", "away_team": "UTA",
                                    "home_team": "LAC", "time_et": "tea time"},
             headers=BOD).status_code == 422)
check("bad date is a 422",
      c.post("/api/schedule", json={"date": "Nov 5", "away_team": "UTA",
                                    "home_team": "LAC"}, headers=BOD).status_code == 422)
check("unknown team is a 422",
      c.post("/api/schedule", json={"date": "2026-11-05", "away_team": "SEA",
                                    "home_team": "LAC"}, headers=BOD).status_code == 422)
check("a team cannot host itself",
      c.post("/api/schedule", json={"date": "2026-11-05", "away_team": "LAC",
                                    "home_team": "LAC"}, headers=BOD).status_code == 422)

# ── the one structural rule ───────────────────────────────────────────────────

print("a team plays once a day")
r = c.post("/api/schedule", json={"date": "2026-10-20", "away_team": "DET", "home_team": "MIA"},
           headers=BOD)
check("double-booking a team is a 409", r.status_code == 409)
check("and the message names the game in the way", "DET" in r.json()["detail"])
check("the conflicting game was not written", len([x for x in games() if x["date"] == "2026-10-20"]) == 2)
r = c.post("/api/schedule", json={"date": "2026-10-20", "away_team": "DET", "home_team": "MIA",
                                  "allow_conflict": True}, headers=BOD)
check("allow_conflict lets a doubleheader through", r.status_code == 200)
dh_id = r.json()["id"]
check("two teams on the same day are fine otherwise",
      c.post("/api/schedule", json={"date": "2026-10-20", "away_team": "UTA",
                                    "home_team": "SAS"}, headers=BOD).status_code == 200)
c.delete(f"/api/schedule/{dh_id}", headers=BOD)

# ── editing ───────────────────────────────────────────────────────────────────

print("editing")
check("retiming a game does not conflict with itself",
      c.patch("/api/schedule/aaa", json={"time_et": "8:00p"}, headers=BOD).status_code == 200)
check("the new time stuck", [x for x in games() if x["id"] == "aaa"][0]["time_et"] == "8:00p")
check("a seeded row keeps its source_id through an edit",
      [x for x in games() if x["id"] == "aaa"][0]["source_id"] == "202610200DET")
check("a partial patch leaves the other fields alone",
      [x for x in games() if x["id"] == "aaa"][0]["away_team"] == "BOS")

# ccc is LAL @ GSW on the 22nd. Park LAL on the 27th, then try to walk ccc onto
# it: the clash is on the *away* team, and via a date change rather than an
# insert, which is the case a naive rule check misses.
c.post("/api/schedule", json={"date": "2026-10-27", "away_team": "LAL", "home_team": "SAC"},
       headers=BOD)
check("moving a game onto a date one of its teams already plays is a 409",
      c.patch("/api/schedule/ccc", json={"date": "2026-10-27"}, headers=BOD).status_code == 409)
check("the move was not applied",
      [x for x in games() if x["id"] == "ccc"][0]["date"] == "2026-10-22")
check("allow_conflict overrides a move too",
      c.patch("/api/schedule/ccc", json={"date": "2026-10-27", "allow_conflict": True},
              headers=BOD).status_code == 200)
c.patch("/api/schedule/ccc", json={"date": "2026-10-22"}, headers=BOD)
check("moving it somewhere free works",
      c.patch("/api/schedule/ccc", json={"date": "2026-10-25", "note": "Cup replacement"},
              headers=BOD).status_code == 200)
moved = [x for x in games() if x["id"] == "ccc"][0]
check("date and note both applied", (moved["date"], moved["note"]) == ("2026-10-25", "Cup replacement"))
check("patching to itself is a 422",
      c.patch("/api/schedule/ccc", json={"home_team": "LAL"}, headers=BOD).status_code == 422)
check("a member without bod cannot edit",
      c.patch("/api/schedule/ccc", json={"note": "no"}, headers=PLAIN).status_code == 403)
check("patching an unknown id is a 404",
      c.patch("/api/schedule/nope", json={"note": "x"}, headers=BOD).status_code == 404)

# ── ids address a game across seasons ─────────────────────────────────────────

print("an id finds its own season")
check("a past season's game is reachable without naming the season",
      c.patch("/api/schedule/old", json={"note": "Christmas"}, headers=BOD).status_code == 200)
check("and it was written to that season's file, not the current one",
      [x for x in games("25-26") if x["id"] == "old"][0]["note"] == "Christmas")
check("the current season did not gain a row", "old" not in ids())

# ── deleting ──────────────────────────────────────────────────────────────────

print("deleting")
check("a member without bod cannot delete",
      c.delete("/api/schedule/bbb", headers=PLAIN).status_code == 403)
check("bod can delete", c.delete("/api/schedule/bbb", headers=BOD).status_code == 200)
check("it is gone", "bbb" not in ids())
check("deleting it twice is a 404", c.delete("/api/schedule/bbb", headers=BOD).status_code == 404)
check("the rest of the season is untouched", "aaa" in ids() and "ccc" in ids())

# ── streamers ─────────────────────────────────────────────────────────────────

print("streamers")
check("an unclaimed game still reports the field",
      c.get("/api/schedule").json()["games"][0]["streamer"] is None)
check("a member without the role cannot claim",
      c.post("/api/schedule/aaa/streamer", headers=PLAIN).status_code == 403)
check("no token cannot claim",
      c.post("/api/schedule/aaa/streamer").status_code in (401, 403))
check("dropping a claim nobody holds is a 404",
      c.delete("/api/schedule/aaa/streamer", headers=STREAM).status_code == 404)

r = c.post("/api/schedule/aaa/streamer", headers=STREAM)
check("a streamer can claim", r.status_code == 200)
check("under their own name", r.json()["streamer"] == "Streamy")
check("and it is public with no token at all",
      [x for x in games() if x["id"] == "aaa"][0]["streamer"] == "Streamy")
check("re-claiming your own game is not an error",
      c.post("/api/schedule/aaa/streamer", headers=STREAM).status_code == 200)

r = c.post("/api/schedule/aaa/streamer", headers=STREAM2)
check("a second streamer is a 409, not a join", r.status_code == 409)
check("and the 409 names who holds it", "Streamy" in r.json()["detail"])
check("the held claim is untouched",
      [x for x in games() if x["id"] == "aaa"][0]["streamer"] == "Streamy")

check("claiming a game that does not exist is a 404",
      c.post("/api/schedule/nope/streamer", headers=STREAM).status_code == 404)
check("a game in another season is reachable by id alone",
      c.post("/api/schedule/old/streamer", headers=STREAM).json()["streamer"] == "Streamy")

check("one streamer cannot drop another's claim",
      c.delete("/api/schedule/aaa/streamer", headers=STREAM2).status_code == 403)
check("nor can a member with no role at all",
      c.delete("/api/schedule/aaa/streamer", headers=PLAIN).status_code == 403)
check("the claim survived that",
      [x for x in games() if x["id"] == "aaa"][0]["streamer"] == "Streamy")
check("bod can drop someone else's claim",
      c.delete("/api/schedule/aaa/streamer", headers=BOD).status_code == 200)
check("and it is gone", [x for x in games() if x["id"] == "aaa"][0]["streamer"] is None)
check("a streamer can drop their own",
      c.post("/api/schedule/aaa/streamer", headers=STREAM).status_code == 200 and
      c.delete("/api/schedule/aaa/streamer", headers=STREAM).json()["streamer"] is None)
check("a claim in another season comes off too",
      c.delete("/api/schedule/old/streamer", headers=STREAM).status_code == 200)
check("once dropped the game is claimable by someone else",
      c.post("/api/schedule/aaa/streamer", headers=STREAM2).json()["streamer"] == "Costream")
c.delete("/api/schedule/aaa/streamer", headers=STREAM2)

# Claim first, then revoke the role — the order the real thing happens in, and
# the only way to reach the state the removal path exists to unstick.
c.post("/api/schedule/ccc/streamer", headers=STREAM)
MEMBERS["Streamy"]["roles"] = []
check("a revoked streamer cannot claim anything new",
      c.post("/api/schedule/aaa/streamer", headers=STREAM).status_code == 403)
check("but is not stranded on the game they already claimed",
      c.delete("/api/schedule/ccc/streamer", headers=STREAM).status_code == 200)
MEMBERS["Streamy"]["roles"] = ["streamer"]

# ── admin assigning streamers ─────────────────────────────────────────────────

print("assigning streamers")
SENT = []
# Stubbed, so nothing reaches the real inbox file (routers/constants.py
# hardcodes the live data dir).
sched.game_day_notify.streamer_assigned = lambda *a: SENT.append(a)


def streamer_of(gid):
    return [x for x in games() if x["id"] == gid][0]["streamer"]


check("a streamer cannot assign a game",
      c.put("/api/schedule/aaa/streamer", json={"name": "Costream"}, headers=STREAM).status_code == 403)
check("nor can bod",
      c.put("/api/schedule/aaa/streamer", json={"name": "Costream"}, headers=BOD).status_code == 403)
check("nor can bod assign a day",
      c.put("/api/schedule/days/2026-10-20/streamer", json={"name": "Costream"},
            headers=BOD).status_code == 403)
check("assigning to a non-member is a 422",
      c.put("/api/schedule/aaa/streamer", json={"name": "Ghost"}, headers=ADMIN).status_code == 422)
check("assigning to a member without the role is a 422",
      c.put("/api/schedule/aaa/streamer", json={"name": "Nobody"}, headers=ADMIN).status_code == 422)
check("and neither wrote anything", streamer_of("aaa") is None and not SENT)

c.post("/api/schedule/aaa/streamer", headers=STREAM)
r = c.put("/api/schedule/aaa/streamer", json={"name": "Costream"}, headers=ADMIN)
check("an admin can assign a game", r.status_code == 200 and r.json()["streamer"] == "Costream")
check("replacing an existing claim rather than 409ing", streamer_of("aaa") == "Costream")
check("the new streamer and the replaced one are both named to notify",
      len(SENT) == 1 and SENT[0][0] == "Costream" and SENT[0][4] == ["Streamy"])
SENT.clear()
c.put("/api/schedule/aaa/streamer", json={"name": "Costream"}, headers=ADMIN)
check("assigning the same streamer again sends nothing", not SENT)
check("an admin can assign themselves",
      c.put("/api/schedule/ccc/streamer", json={"name": "Root"}, headers=ADMIN).json()["streamer"] == "Root")
SENT.clear()

# Whatever the edits above left on that date; there are at least two.
day_ids = sorted(x["id"] for x in games() if x["date"] == "2026-10-20")
r = c.put("/api/schedule/days/2026-10-20/streamer", json={"name": "Streamy"}, headers=ADMIN)
check("an admin can assign a whole day", r.status_code == 200 and len(day_ids) >= 2)
check("it returns that day's games", sorted(x["id"] for x in r.json()) == day_ids)
check("every game that day is theirs", all(streamer_of(x) == "Streamy" for x in day_ids))
check("a game on another day is untouched", streamer_of("ccc") == "Root")
check("one message for the day, naming who was replaced",
      len(SENT) == 1 and len(SENT[0][2]) == len(day_ids) and SENT[0][4] == ["Costream"])
check("a day with no games is a 404",
      c.put("/api/schedule/days/2026-10-21/streamer", json={"name": "Streamy"},
            headers=ADMIN).status_code == 404)
check("a bad date is a 422",
      c.put("/api/schedule/days/10-20/streamer", json={"name": "Streamy"},
            headers=ADMIN).status_code == 422)
for gid in day_ids + ["ccc"]:
    c.delete(f"/api/schedule/{gid}/streamer", headers=ADMIN)
check("an admin can still drop assigned claims", all(streamer_of(x) is None for x in day_ids + ["ccc"]))

# ── stream flag ────────────────────────────────────────────────────────────────

print("stream flag")
check("an unflagged game still reports the field",
      c.get("/api/schedule").json()["games"][0]["stream"] is False)
check("a member without the role cannot mark",
      c.post("/api/schedule/aaa/stream", headers=PLAIN).status_code == 403)
check("no token cannot mark",
      c.post("/api/schedule/aaa/stream").status_code in (401, 403))
check("unmarking a game not flagged is a 404",
      c.delete("/api/schedule/aaa/stream", headers=STREAM).status_code == 404)

r = c.post("/api/schedule/aaa/stream", headers=STREAM)
check("a streamer can mark", r.status_code == 200)
check("the flag is set", r.json()["stream"] is True)
check("and it is public with no token at all",
      [x for x in games() if x["id"] == "aaa"][0]["stream"] is True)
check("marking an already-flagged game is not an error",
      c.post("/api/schedule/aaa/stream", headers=STREAM).status_code == 200)
check("a *different* streamer can mark or unmark it too — no holder concept",
      c.delete("/api/schedule/aaa/stream", headers=STREAM2).json()["stream"] is False)

check("the flag is independent of who (if anyone) is the claimed streamer",
      c.post("/api/schedule/ccc/stream", headers=STREAM2).json()["stream"] is True and
      [x for x in games() if x["id"] == "ccc"][0]["streamer"] is None)
c.delete("/api/schedule/ccc/stream", headers=STREAM2)

check("marking a game that does not exist is a 404",
      c.post("/api/schedule/nope/stream", headers=STREAM).status_code == 404)
check("a game in another season is reachable by id alone",
      c.post("/api/schedule/old/stream", headers=STREAM).json()["stream"] is True)
c.delete("/api/schedule/old/stream", headers=STREAM)

# ── the file stays readable ───────────────────────────────────────────────────

print("the file on disk")
raw = json.loads((TMP / "schedule-26-27.json").read_text())
dates = [x["date"] for x in raw["games"]]
check("kept in date order", dates == sorted(dates))
same_day = [x["time_et"] for x in raw["games"] if x["date"] == "2026-10-20"]
check("and in tip-off order within a date", same_day == sorted(same_day, key=sched._time_key))
check("the season and source survived every write",
      raw["season"] == "26-27" and raw["source"] == "test")
check("every game has the full shape",
      all(set(x) == {"id", "date", "time_et", "away_team", "home_team",
                     "arena", "note", "source_id"} for x in raw["games"]))
check("an unclaimed game carries no streamer key on disk",
      not any("streamer" in x for x in raw["games"]))
check("an unflagged game carries no stream key on disk",
      not any("stream" in x for x in raw["games"]))

# ── batch stream flags (the Planner's Save all) ──────────────────────────────

print("stream batch")
seed("27-28", [
    g("b1", "2027-11-01", "BOS", "DET"), g("b2", "2027-11-01", "PHI", "NYK"),
    g("b3", "2027-11-02", "LAL", "GSW"), g("b4", "2027-11-03", "MIA", "ORL"),
    {**g("b5", "2027-11-03", "DEN", "UTA"), "stream": True, "stream_buyer": "Buyer"},
    {**g("b6", "2027-11-04", "SAC", "PHX"), "stream": True},
    g("b7", "2027-11-04", "HOU", "DAL"),
])


def flagged27():
    return {x["id"] for x in games("27-28") if x["stream"] and not x.get("stream_buyer")}


B = "/api/schedule/stream-batch?season=27-28"
check("a non-streamer can't save a batch",
      c.post(B, json={"picks": [{"date": "2027-11-01", "game_id": "b1"}]}, headers=PLAIN).status_code == 403)
r = c.post(B, json={"picks": [{"date": "2027-11-01", "game_id": "b1"}, {"date": "2027-11-04", "game_id": "b7"},
                              {"date": "2027-11-02", "game_id": "b9"}]}, headers=STREAM)
check("one bad pick refuses the whole batch", r.status_code == 409 and flagged27() == {"b6"})
probs = r.json()["detail"]["problems"]
check("and names every bad day",
      any("2027-11-04" in x and "already set to SAC @ PHX" in x for x in probs)
      and any("2027-11-02" in x and "no game b9" in x for x in probs) and len(probs) == 2)
r = c.post(B, json={"picks": [{"date": "2027-11-02", "game_id": "b1"}]}, headers=STREAM)
check("a game on another date is refused", r.status_code == 409 and "is on 2027-11-01" in r.json()["detail"]["problems"][0])
r = c.post(B, json={"picks": [{"date": "2027-11-03", "game_id": "b5"}]}, headers=STREAM)
check("a bought game can't be a pick", r.status_code == 409 and "bought" in r.json()["detail"]["problems"][0])
r = c.post(B, json={"picks": [{"date": "2027-11-01", "game_id": "b1"}, {"date": "2027-11-01", "game_id": "b2"}]},
           headers=STREAM)
check("two picks for one day are refused", r.status_code == 409)
check("an empty batch is a 422", c.post(B, json={"picks": []}, headers=STREAM).status_code == 422)
r = c.post(B, json={"picks": [{"date": "2027-11-01", "game_id": "b1"}, {"date": "2027-11-02", "game_id": "b3"},
                              {"date": "2027-11-03", "game_id": "b4"}]}, headers=STREAM)
check("a clean batch flags every pick at once",
      r.status_code == 200 and flagged27() == {"b1", "b3", "b4", "b6"} and len(r.json()["flagged"]) == 3)
check("a day whose only stream was bought still took its pick",
      next(x for x in games("27-28") if x["id"] == "b4")["stream"])
check("the bought game is untouched",
      next(x for x in games("27-28") if x["id"] == "b5")["stream_buyer"] == "Buyer")
check("admin can save a batch too", c.post(B, json={"picks": [{"date": "2027-11-04", "game_id": "b7"}]},
                                           headers=ADMIN).status_code == 409)  # Nov 4 is already set

print()

# ── bought arena names ────────────────────────────────────────────────────────

print("bought arena names")
seed("24-25", [
    {**g("h1", "2024-11-01", "BOS", "OKC"), "arena": "Paycom Center"},
    {**g("h2", "2024-11-05", "DAL", "OKC"), "arena": "Paycom Center"},
    {**g("h3", "2024-11-09", "MIA", "OKC"), "arena": "Paycom Center"},
    {**g("n1", "2024-11-07", "OKC", "LAL"), "arena": ""},
    {**g("n2", "2024-11-12", "UTA", "OKC"), "arena": "Mexico City Arena"},
])
(TMP / "arena-names.json").write_text(json.dumps({"OKC": [
    {"name": "Fart Arena", "by": "bryn", "bid": 100, "at": "2024-11-04T20:00:00+00:00"}]}))
sched._arena_cache["checked"] = 0
named = {x["id"]: x["arena"] for x in games("24-25")}
check("a game before the purchase keeps the old name", named["h1"] == "Paycom Center")
check("a home game from the purchase day on gets the bought name",
      named["h2"] == "Fart Arena" and named["h3"] == "Fart Arena")
check("a neutral site keeps its own name", named["n2"] == "Mexico City Arena")
check("a game with no arena stays blank", named["n1"] == "")
raw = json.loads((TMP / "schedule-24-25.json").read_text())
check("the file keeps the real arena", all(x["arena"] != "Fart Arena" for x in raw["games"]))
(TMP / "arena-names.json").write_text(json.dumps({"OKC": [
    {"name": "Fart Arena", "by": "bryn", "bid": 100, "at": "2024-11-04T20:00:00+00:00",
     "pulled": {"by": "Root", "reason": "test"}}]}))
sched._arena_cache["checked"] = 0
check("a pulled name falls back to the real one",
      {x["id"]: x["arena"] for x in games("24-25")}["h3"] == "Paycom Center")

if FAILS:
    print(f"{len(FAILS)} FAILED: " + ", ".join(FAILS))
    sys.exit(1)
print("all checks passed")
