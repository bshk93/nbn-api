"""Front office notifications (routers/fo_*.py).

Nothing here touches Discord or the live data directory: every file points at a
temp directory and `send_now` records instead of posting.

    venv/bin/python3 tests/test_fo_notify.py
"""
from __future__ import annotations

import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402

from routers import (auth, fo_buttons, fo_channels as ch, fo_hooks, fo_jobs, fo_messages as m,  # noqa: E402
                     fo_notify as fo, trade_requests as tr, trc_discord, trc_notify)

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


def refused(fn, code):
    try:
        fn()
    except HTTPException as e:
        return e.status_code == code
    return False


tmp = tempfile.TemporaryDirectory()
D = Path(tmp.name)
fo.SETTINGS_FILE, fo.STATE_FILE, fo.OUTBOX_DIR = D / "settings.json", D / "state.json", D / "outbox"
ch.CHANNELS_FILE, fo_jobs.SEEN_FILE = D / "channels.json", D / "seen.json"
fo.log_write = lambda *a, **k: LOG.append(a[1])
LOG, SENT, UP = [], [], {"ok": True}
MEMBERS = {
    "Ana": {"roles": ["sas"], "discord_id": "1"},
    "Bo": {"roles": ["sas"], "discord_id": "2"},
    "Cy": {"roles": ["sas"]},
    "Adm": {"roles": ["admin"], "discord_id": "9"},
    "Lou": {"roles": ["lal"], "discord_id": "3"},
}
auth.load_members = fo.load_members = ch.load_members = trc_discord.load_members = lambda: MEMBERS


def send(channel, payload, **_):
    if UP["ok"]:
        SENT.append((channel, payload))
    return UP["ok"]


CALLS, ERR = [], {}


def call(method, path, body=None):
    """Discord's side: records the request, or raises what ERR holds for it."""
    CALLS.append((method, path))
    for (m_, tail), err in ERR.items():
        if m_ == method and path.endswith(tail):
            raise err
    if path.endswith("/threads"):
        return {"id": f"new{len(CALLS)}", "guild_id": "g", "name": body["name"], "type": body["type"]}
    return {}


ch._call, ch.PARENT, ch.TRIAL = call, "parent", ()
fo.discord_transport.send_now = send
fo.discord_transport.DISCORD_BOT_TOKEN = "test"
NOON, NIGHT = datetime(2026, 12, 22, 12, 0), datetime(2026, 12, 22, 23, 30)
fo.league_now = lambda: NOON
ch._save_json(ch.CHANNELS_FILE, {"teams": {"SAS": {"id": "c1", "name": "Spurs front office", "members": ["1", "2"]},
                                           "LAL": {"id": "c2", "name": "Lakers front office", "members": ["3"]}}})
SAS = {"name": "Ana", "roles": ["sas"]}
MSG = m.msg("Title", "Body")


def clear():
    SENT.clear()
    for p, _ in fo._pending():
        p.unlink()


print("off until enabled")
check("emit does nothing", fo.emit("SAS", "trade_consent", MSG) is False and not fo.OUTBOX_DIR.exists())
fo.enable()

print("the options")
on = {e["id"] for e in m.EVENTS.values() if e["default"] != "off"}
first_two = {e["id"] for e in m.EVENTS.values() if e["group"] in [g["id"] for g in m.GROUPS[:2]]}
check("exactly the first two groups are on by default", on == first_two, on ^ first_two)
for eid, e in m.EVENTS.items():
    ex = e["example"]("SAS")
    payload = fo.render("SAS", ex, test=True)
    ids = [b["custom_id"] for r in ex["buttons"] for b in r]
    if not (ex["title"] and ex["body"] and "None" not in ex["body"] and all(len(i) <= 100 for i in ids)
            and len(payload.get("components") or []) <= 5):
        check(f"{eid} has a good example", False, ex)
    if ids:
        check(f"{eid}'s test buttons are off", all(b.get("disabled") for r in payload["components"]
                                                   for b in r["components"] if b["style"] != 5))

print("settings")
v = fo.get_settings("sas", SAS)
check("view has every option with an example", len(v["events"]) == len(m.EVENTS) and all(x["example"]["body"] for x in v["events"]))
check("front office is literal role holders", [x["name"] for x in v["members"]] == ["Ana", "Bo", "Cy"])
check("another team can't read it", refused(lambda: fo.get_settings("LAL", SAS), 403))
check("another team can't write it", refused(lambda: fo.put_settings("LAL", fo.SettingsUpdate(quiet=False), SAS), 403))
check("unknown option refused", refused(lambda: fo.put_settings("SAS", fo.SettingsUpdate(levels={"x": "off"}), SAS), 422))
check("unknown level refused", refused(lambda: fo.put_settings("SAS", fo.SettingsUpdate(levels={"awards": "loud"}), SAS), 422))
check("outsider can't be put on the ping list", refused(lambda: fo.put_settings("SAS", fo.SettingsUpdate(members={"Lou": True}), SAS), 422))
v = fo.put_settings("SAS", fo.SettingsUpdate(levels={"trade_consent": "ping"}, members={"Bo": False}), SAS)
check("a change is kept", next(x for x in v["events"] if x["id"] == "trade_consent")["level"] == "ping")
check("only changes are stored", fo.load_settings()["SAS"]["levels"] == {"trade_consent": "ping"})

print("sending")
fo.emit("SAS", "trade_consent", MSG)
check("the outbox keeps itself out of the backup", (fo.OUTBOX_DIR / ".gitignore").read_text() == "*\n")
check("sent to the team's thread", fo.drain() == 1 and SENT[0][0] == "c1")
check("pings linked members left on", SENT[0][1]["content"] == "<@1>" and SENT[0][1]["allowed_mentions"] == {"parse": [], "users": ["1"]})
clear()
fo.emit("LAL", "trade_consent", MSG)
fo.drain()
check("post level pings nobody", "content" not in SENT[0][1] and SENT[0][1]["allowed_mentions"]["users"] == [])
check("an off option isn't queued", fo.emit("LAL", "awards", MSG) is False)
check("a team with no thread isn't queued", fo.emit("BOS", "trade_consent", MSG) is False)
clear()
fo.emit("LAL", "trade_consent", MSG)
fo.put_settings("LAL", fo.SettingsUpdate(levels={"trade_consent": "off"}), {"name": "Lou", "roles": ["lal"]})
fo.drain()
check("switching off stops what was waiting", not SENT and not fo._pending())
fo.put_settings("LAL", fo.SettingsUpdate(levels={"trade_consent": "post"}), {"name": "Lou", "roles": ["lal"]})
fo.emit("SAS", "trade_consent", MSG, ref="trade:1")
fo.emit("LAL", "trade_consent", MSG, ref="trade:1")
fo.drop("trade:1", "SAS")
check("drop is per team", [i["team"] for _, i in fo._pending()] == ["LAL"])
clear()

print("quiet hours")
fo.league_now = lambda: NIGHT
fo.emit("SAS", "trade_consent", MSG)
fo.emit("LAL", "trade_consent", MSG)
fo.drain(now=NIGHT.timestamp())
check("a ping waits, a plain post doesn't", [c for c, _ in SENT] == ["c2"])
check("it waits until 8am", fo._pending()[0][1]["not_before"] == datetime(2026, 12, 23, 8, 0).timestamp())
fo.league_now = lambda: datetime(2026, 12, 23, 8, 1)
fo.drain(now=datetime(2026, 12, 23, 8, 1).timestamp())
check("then goes out", [c for c, _ in SENT] == ["c2", "c1"])
fo.league_now = lambda: NOON
clear()

print("Discord down, and repeats")
UP["ok"] = False
fo.emit("SAS", "trade_consent", MSG)
t = time.time()
for i in range(fo.MAX_TRIES):
    fo.drain(now=t + i * (fo.RETRY_SECONDS + 1))
check("gives up after its tries, and says so", not fo._pending() and fo.get_settings("SAS", SAS)["thread"]["last_error"])
UP["ok"] = True
MORE = m.msg("More", "Several")
fo.emit("SAS", "negotiation", MSG, ref="t", gap=1800, again=MORE)
fo.drain(now=t)
fo.emit("SAS", "negotiation", MSG, ref="t", gap=1800, again=MORE)
fo.emit("SAS", "negotiation", MSG, ref="t", gap=1800, again=MORE)
fo.drain(now=t + 60)
check("one per gap", len(SENT) == 1 and len(fo._pending()) == 1)
fo.drain(now=t + 1900)
check("the rest arrive as one", len(SENT) == 2 and SENT[1][1]["embeds"][0]["title"] == "More")
check("a good send clears the error", not fo.get_settings("SAS", SAS)["thread"]["last_error"])
clear()

print("threads")
clear(); CALLS.clear()
SAVED = ch.load()
ch.sync("SAS"); ch.sync("LAL")
check("nothing to change means no calls", not CALLS)
MEMBERS["Bea"] = {"roles": ["bos"], "discord_id": "5"}
ch.sync()
made = ch.load()["teams"]["BOS"]
check("a team gets one thread, with its people in it",
      [c for c in CALLS if c[0] == "POST"] == [("POST", "/channels/parent/threads")] and made["members"] == ["5"])
check("it is introduced", SENT and SENT[0][0] == made["id"] and "Boston Celtics" in SENT[0][1]["embeds"][0]["title"])
check("a team with nobody linked gets none", "CHI" not in ch.load()["teams"] and "linked" in ch.status("CHI")["problem"])
check("an admin isn't added to a team they aren't on", not any(c[1].endswith("/9") for c in CALLS))
clear(); CALLS.clear()
ch.sync()
check("and only one thread", not CALLS)

MEMBERS["Bo"]["roles"] = []
fo.emit("SAS", "trade_consent", MSG)
ERR[("DELETE", "/2")] = ch.DiscordError(403)
ch.sync()
check("nothing posts while a former member is still in", ch.held("SAS") and fo.drain() == 0 and len(fo._pending()) == 1)
check("nor does a test", refused(lambda: fo.send_test("SAS", fo.TestBody(event="trade_consent"), SAS), 409))
ERR.clear(); CALLS.clear()
ch.sync()
check("a failure waits before trying again", not CALLS)
ch._retry_at.clear()
ch.sync()
check("then they are removed and it posts", ch.load()["teams"]["SAS"]["members"] == ["1"] and fo.drain() == 1)
check("a quiet thread is reopened first", CALLS[0] == ("PATCH", "/channels/c1"))
MEMBERS["Bo"]["roles"] = ["sas"]

ERR[("PUT", "/2")] = ch.DiscordError(404, 10013)
ch.sync(); CALLS.clear(); ch.sync()
v = fo.get_settings("SAS", SAS)
check("someone Discord won't add is shown, not retried", not CALLS and
      [x["in_thread"] for x in v["members"]] == [True, False, False])
ERR.clear()
v = fo.sync_thread("SAS", SAS)
check("the button tries everyone again", [x["in_thread"] for x in v["members"]] == [True, True, False])
check("another team can't press it", refused(lambda: fo.sync_thread("LAL", SAS), 403))
ERR[("PATCH", "/c1")] = ch.DiscordError(404, ch.UNKNOWN_CHANNEL)
v = fo.sync_thread("SAS", SAS)
check("a deleted thread is replaced", v["thread"]["connected"] and ch.channel_id("SAS") not in (None, "c1"))
ERR.clear()
ERR[("POST", "/threads")] = ch.DiscordError(403)
ch._save("SAS", None); ch.sync()
check("missing permission is explained", "permissions" in ch.status("SAS")["problem"] and not ch.channel_id("SAS"))
ERR.clear(); ch._retry_at.clear(); clear()
MEMBERS.pop("Bea")
ch._save_json(ch.CHANNELS_FILE, SAVED)

CALLS.clear()
ch.TRIAL = ("Ana",)
MEMBERS["Bea"] = {"roles": ["bos"], "discord_id": "5"}
ch._save("SAS", {**ch._entry("SAS"), "members": ["1"]}); ch._save("LAL", None)
CALLS.clear(); ch.sync()
check("a trial touches only its own members", not CALLS and not ch.channel_id("LAL") and "tested" in ch.status("BOS")["problem"])
from routers import tradeblock_nudge as tn  # noqa: E402
NUDGED, real_nudge = [], tn.sweep_tradeblock_nudges
tn.sweep_tradeblock_nudges = lambda: NUDGED.append(1)
fo_jobs.DAILY["block_reminders"]()
check("and sends no inbox reminders", not NUDGED)
ch.TRIAL = ()
fo_jobs.DAILY["block_reminders"]()
check("which start at launch", NUDGED == [1])
tn.sweep_tradeblock_nudges = real_nudge
MEMBERS.pop("Bea")
ch._save_json(ch.CHANNELS_FILE, SAVED)

print("buttons")
DONE = []
ITEM = {"id": "r1", "status": "awaiting_consent", "parties": ["SAS", "LAL"], "consents": {"SAS": {}, "LAL": {}},
        "created_by": "Lou", "trade": {"transfers": []}}
tr._load_store = lambda: {"items": [{"id": "other"}, ITEM]}
tr.consent_trade_request = lambda rid, info, version: DONE.append(("consent", rid, info))
tr.withdraw_trade_request = lambda rid, body, info: DONE.append(("withdraw", rid, info))
consent = m.trade_consent("SAS", ["SAS", "LAL"], "legs", "Lou", "r1", "/x")


def click(did, custom_id):
    return fo_buttons.handle({"member": {"user": {"id": did}}, "data": {"custom_id": custom_id},
                              "message": {"embeds": [{"description": "d"}], "components": fo.components(consent)}})


check("an unlinked clicker is refused", click("77", "fo:consent:SAS:r1")["type"] == 4 and not DONE)
check("another team is refused", click("3", "fo:consent:SAS:r1")["type"] == 4 and not DONE)
check("an admin outside the team is refused", click("9", "fo:consent:SAS:r1")["type"] == 4 and not DONE)
r = click("1", "fo:consent:SAS:r1")
check("a member consents for that team only", DONE == [("consent", "r1", {"name": "Ana", "roles": ["sas"]})], DONE)
left = [b for row in r["data"]["components"] for b in row["components"]]
check("the message says so and drops its buttons", r["type"] == 7 and "Ana gave SAS's consent" in r["data"]["embeds"][0]["description"]
      and [b["style"] for b in left] == [5], left)
click("1", "fo:decline:SAS:r1")
check("decline withdraws", DONE[-1][0] == "withdraw")
ITEM["status"] = "balloting"
n = len(DONE)
click("1", "fo:decline:SAS:r1")
check("a stale button changes nothing", len(DONE) == n)
ITEM["status"], ITEM["version"] = "awaiting_consent", 2
r = click("1", "fo:consent:SAS:r1")
click("1", "fo:decline:SAS:r1")
check("nor does one from before a counter", len(DONE) == n and "terms have changed" in r["data"]["embeds"][0]["description"])
countered = m.trade_consent("SAS", ["SAS", "LAL"], "legs", "Lou", "r1", "/x", changed=True, countered_by="Lee", version=2)
check("a counter's message says who, and its buttons name the terms", "Lee countered" in countered["body"]
      and "fo:consent:SAS:r1:2" in str(countered), countered)
click("1", "fo:consent:SAS:r1:2")
check("and they work", DONE[-1][:2] == ("consent", "r1") and len(DONE) == n + 1)
ITEM.pop("version")
check("the message explains the buttons", "at once" in consent["body"] or "right away" in consent["body"], consent["body"])

print("hooks")
clear()
fo_hooks._name = lambda s: {"doe-john": "John Doe"}.get(s, s)
trc_notify.load_player_bios = lambda: {}
fo_hooks.trade_proposed(ITEM)
check("a proposal reaches every party", sorted(i["team"] for _, i in fo._pending()) == ["LAL", "SAS"])
fo_hooks.trade_consented(ITEM, ["LAL"])
check("consent on the site drops the waiting ask", [i["team"] for _, i in fo._pending()] == ["SAS"])
fo_hooks.trade_update({**ITEM, "status": "withdrawn"}, "gone")
check("a withdrawal replaces the ask with the news", [i["event"] for _, i in fo._pending()] == ["trade_updates"] * 2)
clear()
fo_hooks.waiver_resolved("LAL", "doe-john", "SAS")
fo_hooks.offer_sheet_received({"retaining_team": "SAS", "teams": ["LAL"], "player": "doe-john"})
fo_hooks.offer_sheet_decided({"retaining_team": "SAS", "offering_team": "LAL", "player": "doe-john", "outcome": "matched"})
fo_hooks.team_options_due("SAS", "24 hours", "Tuesday, Jun 30", [{"slug": "doe-john", "year": "27-28"}])
fo_hooks.fa_offer({"team": "SAS", "player": "doe-john"}, "Sent back: more money")
fo_hooks.extension({"team": "SAS", "player": "doe-john"}, "Voting closed: approved")
fo_hooks.negotiation("SAS", "John Doe", "Ana", "/x", "thread:1")
got = [(i["team"], i["event"]) for _, i in fo._pending()]
# LAL's result ones are in group 2, so on; a team's own chat message is not echoed back to it.
check("each lands on the right team", sorted(got) == sorted([
    ("LAL", "waiver_claims"), ("SAS", "offer_sheet"), ("LAL", "offer_sheet_result"),
    ("SAS", "team_options"), ("SAS", "fa_offers"), ("SAS", "extensions")]), got)
check("players are named, not slugged", all("doe-john" not in str(i["msg"]) for _, i in fo._pending()))
clear()
fo_hooks.negotiation("SAS", "John Doe", "Lou", "/x", "thread:1")
check("the committee's message is told", len(fo._pending()) == 1)
clear()
fo.put_settings("SAS", fo.SettingsUpdate(levels={"watchlist": "post", "injuries": "post", "game_live": "post"}), SAS)
s = fo.load_settings()
s["SAS"]["watchlist"] = ["doe-john"]
fo._save_json(fo.SETTINGS_FILE, s)
fo_hooks.released("BOS", "doe-john")
fo_hooks.released("BOS", "someone-else")
fo_hooks.stream_live([("SAS", "BOS")], "https://nbn.today")
fo_hooks.injuries("2026-12-22", [
    {"slug": "doe-john", "team": "SAS", "kind": "new", "before": None,
     "after": {"status": "Out", "injury": "Ankle", "duration": "2 weeks"}},
    {"slug": "x", "team": "SAS", "kind": "healed", "before": {"injury": "Knee"}, "after": None}], {"doe-john": "John Doe"})
check("watchlist, stream and injuries", [i["event"] for _, i in fo._pending()] == ["watchlist", "game_live", "injuries"],
      [i["event"] for _, i in fo._pending()])
fo_hooks.trade_proposed({})
check("a broken hook doesn't raise", True)
clear()

print("rotation left behind")
from routers import coaching_settings as cs, inbox, players
ROSTER, INBOX, READ = {"SAS": ["b", "new"]}, [], []
SAVED = {"SAS": {"minutes": {"PG": {"slug": "doe-john", "minutes": 32}, "SG": {"slug": "b", "minutes": 30},
                             "6": {"slug": "c", "minutes": 0}, "7": {"slug": "d", "minutes": 12}}}}
cs._roster_slugs, cs.load_coaching_settings = lambda t: ROSTER.get(t, []), lambda: SAVED
inbox.notify_role = lambda role, text, **k: INBOX.append((role, text, k))
inbox.mark_read_where = lambda match, **k: READ.append(match({"ref": "rotation:SAS"}))


def leave(removals):
    fo_hooks.left_roster(removals)
    work, fo._later[:] = list(fo._later), []
    for fn in work:
        fn()


leave({"SAS": {"doe-john"}, "LAL": {"z"}})
got = [i for _, i in fo._pending()]
check("the team is told once, on by default", [(i["team"], i["event"]) for i in got] == [("SAS", "rotation_gap")], got)
body = got[0]["msg"]["body"]
check("names him, his slot, and anyone else missing", "John Doe" in body and "starting PG, 32" in body and "**d** (bench" in body, body)
check("a player set for no minutes isn't missed", "**c**" not in body, body)
check("the inbox hears it too", len(INBOX) == 1 and INBOX[0][0] == "sas", INBOX)
leave({"SAS": {"d"}})
check("a second departure replaces the waiting notice", len(fo._pending()) == 1)
fo_hooks.rotation_saved("SAS")
check("saving a rotation drops it and reads the inbox copy", fo._pending() == [] and READ[-1] is True)
leave({"SAS": {"c"}})
leave({"SAS": {"someone-else"}})
check("someone outside the rotation says nothing", fo._pending() == [])
ROSTER["SAS"] = ["doe-john", "b", "d"]
leave({"SAS": {"doe-john"}})
check("an undone transaction says nothing", fo._pending() == [])
players._scrub_trading_block({"SAS": set()}, {})
check("an empty removal queues nothing", fo._later == [])
clear()

print("daily jobs")
rp = fo_jobs.roster_problems
check("in season over 15", rp({"roster": 16, "two_way": 2}, in_season=True, days_to_opening=None))
check("15 is fine", not rp({"roster": 15, "two_way": 2}, in_season=True, days_to_opening=None))
check("13 is roster_minimum's to say", not rp({"roster": 13, "two_way": 0}, in_season=False, days_to_opening=90))
hist = lambda *v: [{"date": d, "roster": n} for d, n in v]
rel = lambda at, team="BOS": {"type": "release", "created_at": at, "details": {"team": team}}
since = lambda rows, led, today="2026-12-30": fo_jobs.short_since("BOS", rows, led, date.fromisoformat(today)).isoformat()
late = hist(("2026-12-26", 15), ("2026-12-27", 15), ("2026-12-28", 13), ("2026-12-29", 13))
check("an evening move counts from its own day", since(late, [rel("2026-12-27T23:46:01Z")]) == "2026-12-27")
check("another team's move doesn't", since(late, [rel("2026-12-27T23:46:01Z", "NOP")]) == "2026-12-28")
check("short again after a fix starts over", since(hist(("2026-12-01", 13), ("2026-12-05", 14), ("2026-12-06", 13)), []) == "2026-12-06")
check("short since the last snapshot", since(hist(("2026-12-29", 14)), []) == "2026-12-30")
D = date.fromisoformat
clock = lambda today, *spans: fo_jobs.strike_clock(D("2026-12-26"), D(today), [(D(a), b and D(b)) for a, b in spans])
strikes = [clock(d)[0] for d in ("2026-12-26", "2027-01-01", "2027-01-02", "2027-01-15", "2027-01-16")]
check("strikes at 1, 2 and 3 weeks, then none", strikes == [7, 1, 7, 1, None], strikes)
check("a pending offer stops the clock", clock("2026-12-30", ("2026-12-30", None)) == (3, 0, True)
      and clock("2027-01-05", ("2026-12-30", None)) == (3, 6, True))
check("a lost one restarts it where it was", clock("2027-01-01", ("2026-12-30", "2027-01-01")) == (3, 2, False)
      and clock("2027-01-03", ("2026-12-30", "2027-01-01")) == (1, 2, False))
check("overlapping offers count once", clock("2027-01-02", ("2026-12-30", "2027-01-01"), ("2026-12-31", "2027-01-02")) == (3, 3, False))
check("one decided before the clock started changes nothing", clock("2026-12-30", ("2026-12-23", "2026-12-26")) == (3, 0, False))
check("a pause after the first strike doesn't bring it back", clock("2027-01-06", ("2027-01-04", None)) == (5, 2, True))
check("nothing to pause after the last strike", clock("2027-01-20", ("2027-01-18", None))[2] is False)

offer = lambda *h, type="player", end=None, team="BOS": {
    "team": team, "archived_at": end, "offer": {"contract": {"type": type}}, "history": [{"to": to, "ts": ts} for to, ts in h]}
SUB = ("submitted", "2026-12-30T14:30:42.992558+00:00")
led = lambda type, id="x", at="2026-12-30T15:00:00Z", **d: {"type": type, "id": id, "date": at[:10], "created_at": at, "details": d}
spans = lambda offers=(), ledger=(): [(str(a), b and str(b)) for a, b in fo_jobs.pending_spans("BOS", list(offers), list(ledger))]
check("a submitted offer is pending", spans([offer(("draft", "2026-12-28T00:00:00+00:00"), SUB)]) == [("2026-12-30", None)])
check("until it is decided, on the league's day", spans([offer(SUB, end="2027-01-02T01:00:00+00:00")]) == [("2026-12-30", "2027-01-01")])
check("or voided", spans([offer(SUB, ("voided", "2026-12-31T15:00:00+00:00"))]) == [("2026-12-30", "2026-12-31")])
check("a returned offer counts again once resubmitted",
      spans([offer(SUB, ("returned", "2026-12-31T15:00:00+00:00"), ("submitted", "2027-01-02T15:00:00+00:00"))])
      == [("2026-12-30", "2026-12-31"), ("2027-01-02", None)])
check("drafts, two-ways and other teams don't count",
      spans([offer(("draft", SUB[1])), offer(SUB, type="two-way"), offer(SUB, team="NOP")]) == [])
claim = led("waiver_claim", "c", team="BOS", released_txn_id="r")
check("a waiver claim is pending", spans(ledger=[claim]) == [("2026-12-30", None)])
check("until the waiver clears", spans(ledger=[claim, led("waiver_clear", at="2026-12-31T15:00:00Z", released_txn_id="r")]) == [("2026-12-30", "2026-12-31")])
check("or it is withdrawn", spans(ledger=[claim, led("waiver_claim_withdraw", at="2026-12-31T15:00:00Z", claim_txn_id="c")]) == [("2026-12-30", "2026-12-31")])
check("a claim on a two-way player doesn't count", spans(ledger=[led("release", "r", _snapshot={"type": "two-way"}), claim]) == [])
sheet = led("offer_sheet", "o", offering_team="BOS", retaining_team="NOP", contract={"type": "player"})
check("an offer sheet is pending until it is decided", spans(ledger=[sheet]) == [("2026-12-30", None)]
      and spans(ledger=[sheet, led("offer_sheet_decision", at="2027-01-01T15:00:00Z", offer_id="o")]) == [("2026-12-30", "2027-01-01")])

from routers import cap_history  # noqa: E402
real = (cap_history._roster_counts, cap_history.read_history, fo_jobs._bios, fo_jobs._today, fo_jobs._load_json)
SIZE, DAY = {"n": 13}, {}
cap_history._roster_counts = lambda t, b, s=None: {"roster": SIZE["n"] if t == "SAS" else 14}
cap_history.read_history = lambda t: hist(("2026-12-26", 14), ("2026-12-27", 13))
fo_jobs._bios, fo_jobs._today, fo_jobs._load_json = dict, lambda: DAY["d"], lambda p, d: d
heard = []
for i in range(30):
    DAY["d"] = date(2026, 12, 27).fromordinal(date(2026, 12, 27).toordinal() + i)
    fo_jobs.roster_minimum()
    if fo._pending():
        heard.append(i)
        clear()
check("told at once, 2 days before each strike, on the date, then weekly", heard == [0, 5, 7, 12, 14, 19, 21, 28], heard)
fo_jobs.CLOCK_STARTS = {("SAS", "2026-12-27"): "2026-12-30"}
DAY["d"] = date(2026, 12, 31)
fo_jobs.roster_minimum()
check("a moved clock moves the strike date", "Wed Jan 6" in fo._pending()[0][1]["msg"]["body"])
clear()
OFFERS = [offer(SUB, team="SAS")]
fo_jobs._load_json = lambda p, d: OFFERS if p == fo_jobs.FA_OFFERS_FILE else d
fo_jobs.roster_minimum()
body = fo._pending()[0][1]["msg"]["body"]
check("a pending offer says the clock is paused and what's left", "**paused**" in body and "**7 days**" in body, body)
clear()
DAY["d"] = date(2027, 1, 3)
fo_jobs.roster_minimum()
check("and says it once", not fo._pending())
OFFERS[0]["archived_at"] = "2027-01-03T01:00:00+00:00"
fo_jobs.roster_minimum()
body = fo._pending()[0][1]["msg"]["body"]
check("losing him gives the new strike date", "paused for 3 days" in body and "Sat Jan 9" in body, body)
clear()
SIZE["n"] = 14
fo_jobs.roster_minimum()
check("fixed: silent and forgotten", not fo._pending() and not fo.with_state(lambda s: s["roster_min"]))
(cap_history._roster_counts, cap_history.read_history, fo_jobs._bios, fo_jobs._today, fo_jobs._load_json) = real
check("offseason 17 is fine until opening night is near",
      not rp({"roster": 17, "two_way": 0}, in_season=False, days_to_opening=60)
      and rp({"roster": 17, "two_way": 0}, in_season=False, days_to_opening=10))
tw = lambda n: fo_jobs.two_way_problems([{"slug": "x", "name": "P.J. X", "games": n}])
check("§ 2.2: 39 two-way games says nothing", tw(39) == [])
check("40 and 49 are one stage, so one message", tw(40)[0][0] == tw(49)[0][0] == "x:near" and "49 of the 50" in tw(49)[0][1])
check("50 is used up, 51 is over", tw(50)[0][0] == "x:used" and tw(51)[0][0] == tw(52)[0][0] == "x:over")
lp = fo_jobs.lineup_problems
mins = {"minutes": {"0": {"slug": "a", "minutes": 30}, "1": {"slug": "b", "minutes": 20}}}
check("a clean lineup", lp(mins, {"a", "b"}, {}, str) == [])
check("an injured and a departed player", len(lp(mins, {"a"}, {"a": {"status": "Out", "injury": "Knee", "duration": "x"}}, str)) == 2)
check("no minutes set", len(lp({}, {"a"}, {}, str)) == 1)
check("fits by position and age", fo_jobs.fits({"wants_positions": ["C"], "wants_assets": ["young"]}, "player", {"pos": ["C"], "age": 21})
      and not fo_jobs.fits({"wants_positions": ["C"], "wants_assets": ["young"]}, "player", {"pos": ["PG"], "age": 21})
      and not fo_jobs.fits(None, "pick", {}))
TOLD, NOW = [], {"v": {"a": 1}}
fo_jobs.CHANGES = {"job": (("awards",), lambda: NOW["v"], lambda old, now: TOLD.append(set(now) - set(old)))}
fo_jobs._changes("job")
check("no one opted in: no baseline", not fo_jobs.SEEN_FILE.exists())
fo.put_settings("SAS", fo.SettingsUpdate(levels={"awards": "post"}), SAS)
fo_jobs.baseline_new()
fo_jobs._changes("job")
check("opting in posts no backlog", TOLD == [set()], TOLD)
NOW["v"] = {"a": 1, "b": 1}
fo_jobs._changes("job")
check("then only what's new", TOLD[-1] == {"b"})
ran = []
fo_jobs.DAILY = {"bad": lambda: 1 / 0, "good": lambda: ran.append(1)}
fo_jobs.league_now = lambda: datetime(2026, 12, 22, 9, 0)
fo_jobs.tick()
fo_jobs.league_now = lambda: datetime(2026, 12, 22, 9, 31)
fo_jobs.tick()
fo_jobs.tick()
check("daily jobs run once, after 9:30, past a failure", ran == [1], ran)

check("the watchlist is never logged by name", not any("doe-john" in x for x in LOG))
tmp.cleanup()
print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
