"""Regression tests for the Trade Request Committee (TRC) pipeline —
routers.trade_requests. Spec: nbn-today/docs/trc-trade-pipeline.md.

What's worth pinning here is the set of decisions, not the CRUD around them:

  * **Proposing, consenting and withdrawing all need a party-team role** —
    any front-office member (owner, GM, coach) can lock the team into a
    trade, not just the owner (changed 2026-10-29).
  * **Every party consents through the same endpoint**, including the
    proposer's own team — no auto-consent for whoever clicked submit.
  * **Exactly 3 approvals** (a fixed count, not a majority of the committee's
    actual size) moves a request to `ready_to_finalize`. A reject ballot
    never auto-rejects — only `trc_head`'s own `/reject` does. Re-voting
    overwrites, it doesn't double-count.
  * **A ballot is a judgment call, not an administrative one** — `admin`
    without the `trc` role cannot cast one, even though `admin` does satisfy
    `require_role("trc_head")` for reject (same as every other
    head-power in this codebase).
  * **Finalize re-checks legality and current ownership live** — a leg that's
    moved since the request was created blocks finalize, which is the
    regression test for the gap this feature's design surfaced: legality
    checks alone never verified a team still holds what it's proposing to
    trade.
  * **A finalized/rejected/withdrawn request is terminal** — no further
    action, and a second finalize 409s rather than double-applying a trade.

Everything is patched into memory — the endpoint functions are called
directly, so nothing touches trade-requests.json in NBS_DATA_DIR and no real
validator or `apply_trade` runs.

    venv/bin/python -m tests.test_trade_requests
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
import routers.trade_requests as tr  # noqa: E402
from routers.transactions import TradeTransfer, TradeAsset  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


def raises(name, status, fn):
    try:
        fn()
    except HTTPException as e:
        check(f"{name} → {status}", e.status_code == status)
        return
    check(f"{name} → {status}", False)


# ── in-memory world ───────────────────────────────────────────────────────────

STORE = {"seq": 0, "items": []}
tr._load_store = lambda: STORE
tr._save_store = lambda s: None
tr.log_write = lambda info, msg: None

# is_front_office is the one auth helper that touches disk (members.json) for
# real, so it's the one stubbed — has_role/require_role are pure over the
# passed-in info dict and safe to leave real.
OWNERS = {"phxOwner": "PHX", "bosOwner": "BOS", "gswOwner": "GSW"}
tr.load_members = lambda: {"trcHead": {"roles": ["trc_head"]}, "trcA": {"roles": ["trc"]},
                           "admin": {"roles": ["admin", "trc"]}}
tr.is_front_office = lambda info, team: OWNERS.get(info["name"]) == team.upper()

tr._require_trade_validatable = lambda body, ctx: None
tr._validation_ctx = lambda: {"bios": {}}
tr._build_team_map = lambda: {}
tr.load_picks = lambda: []
tr._load_conveyance_store_for_shadow_check = lambda: None
tr._trade_fact_sheet = lambda trade, ctx: {"season": "26-27", "teams": {"PHX": {"incoming_salary": 1}}}

NOTIFICATIONS = []
LINKS = []
tr.inbox.notify_team = lambda team, text, link=None, **_: (NOTIFICATIONS.append(("team", team, text)), LINKS.append(link))
tr.inbox.notify_role = lambda role, text, link=None, **_: (NOTIFICATIONS.append(("role", role, text)), LINKS.append(link))

# trc-alerts: the real embed builders run, only the network send is captured.
ALERTS = []
TRADE_POSTS = []


def _capture(msg):
    if msg["channel"] == "trades-chan":
        e = msg["payload"]["embeds"][0]
        TRADE_POSTS.append("\n".join([e["title"], *(f"{f['name']}: {f['value']}" for f in e["fields"]
                                                    if not f["name"].startswith("Who won?"))]))
    else:
        ALERTS.append((msg["channel"], msg["payload"]["embeds"][0]))


tr.trc_notify.transport._enqueue = _capture
tr.trc_notify.DISCORD_TRADES_CHANNEL = "trades-chan"
VOTES = {}
tr.trade_votes._load = lambda: VOTES
tr.trade_votes._save = lambda s: None
tr.trade_votes.tradeblock_board.saved_logos = lambda: {}
tr.trade_votes.load_ovr = lambda: {}
tr.trade_votes.load_player_bios = lambda: {"player-a": {"name": "ALPHA, ANDY"}, "player-b": {"name": "BRAVO, BEN"}}
tr.trc_notify.load_player_bios = lambda: {"player-a": {"name": "ALPHA, ANDY"}, "player-b": {"name": "BRAVO, BEN"}}
LEAGUE_YEAR = {"value": "26-27"}
tr.season_clock.current_season = lambda: LEAGUE_YEAR["value"]
tr.trc_notify.transport.DISCORD_BOT_TOKEN = "test-token"
tr.trc_notify.DISCORD_TRC_CHANNEL = "trc-chan"


def alerts_during(fn):
    """fn's result and the trc-alerts titles posted while it ran. Titles name a
    trade by its teams, not a number, so several BOS ⇄ PHX requests are told
    apart by when their alerts were posted."""
    before = len(ALERTS)
    result = fn()
    return result, [e["title"] for _, e in ALERTS[before:]]

LEGAL = {"value": True}


class FakeCheck:
    def __init__(self, passed, level="error", check="test", message=""):
        self.passed = passed
        self.level = level
        self.check = check
        self.message = message

    def model_dump(self):
        return {"check": self.check, "passed": self.passed, "level": self.level, "message": self.message}


tr._validate_trade = lambda trade, ctx: [] if LEGAL["value"] else [FakeCheck(False)]

OWNERSHIP_PROBLEMS = {"value": []}
tr._trade_leg_ownership_problems = lambda *a, **k: OWNERSHIP_PROBLEMS["value"]
tr._trade_ownership_problems_now = lambda trade: OWNERSHIP_PROBLEMS["value"]

APPLIED = []


def fake_apply_trade(details, date, info, description="", force=False,
                     force_warnings_only=False, relay_to_roster_log=False, agreed_date=None):
    txn = {"id": f"txn{len(APPLIED) + 1}", "type": "trade", "details": details.model_dump(),
           "relay_to_roster_log": relay_to_roster_log, "description": description,
           "force_warnings_only": force_warnings_only, "agreed_date": agreed_date}
    APPLIED.append(txn)
    return txn


tr.apply_trade = fake_apply_trade


def gm(name, *roles):
    return {"name": name, "roles": list(roles)}


PHX_GM = gm("phxGM", "phx")
PHX_OWNER = gm("phxOwner", "phx")
BOS_OWNER = gm("bosOwner", "bos")
GSW_OWNER = gm("gswOwner", "gsw")
OUTSIDER = gm("outsider", "bkn")
TRC_A = gm("trcA", "trc")
TRC_B = gm("trcB", "trc")
TRC_C = gm("trcC", "trc")
TRC_HEAD = gm("trcHead", "trc_head")
ADMIN = gm("admin", "admin")


def transfer(from_team, to_team, slug):
    return TradeTransfer(from_team=from_team, to_team=to_team,
                         assets=[TradeAsset(type="player", slug=slug)])


def body_2team():
    return tr.TradeValidateInput(transfers=[
        transfer("PHX", "BOS", "player-a"),
        transfer("BOS", "PHX", "player-b"),
    ])


def body_3team():
    return tr.TradeValidateInput(transfers=[
        transfer("PHX", "BOS", "player-a"),
        transfer("BOS", "GSW", "player-b"),
        transfer("GSW", "PHX", "player-c"),
    ])


# ══ creation ══════════════════════════════════════════════════════════════════

print("\ncreation")
raises("no party-team role can't propose", 403, lambda: tr.create_trade_request(body_2team(), OUTSIDER))
req = tr.create_trade_request(body_2team(), PHX_GM)
check("starts awaiting_consent", req["status"] == "awaiting_consent")
check("parties derived from transfers", req["parties"] == ["BOS", "PHX"])
check("number assigned", req["number"] == 1)
check("neither team pre-consented", not any(c["consented"] for c in req["consents"].values()))
notified_teams = [n[1] for n in NOTIFICATIONS if n[0] == "team"]
check("every party is notified, the proposer's own team included",
      "BOS" in notified_teams and "PHX" in notified_teams)
phx_text = next(n[2] for n in NOTIFICATIONS if n[:2] == ("team", "PHX"))
check("the proposer's team is told its own consent is still needed",
      "still needs your team's consent" in phx_text)

req3 = tr.create_trade_request(body_3team(), GSW_OWNER)
check("3-team request has all 3 parties", req3["parties"] == ["BOS", "GSW", "PHX"])

# ══ consent ════════════════════════════════════════════════════════════════════

print("\nconsent (any front-office member of the team)")
rid = req["id"]
raises("a member with no role for a party team can't consent", 404,
       lambda: tr.consent_trade_request(rid, gm("gswFrontOffice", "gsw")))
r = tr.consent_trade_request(rid, gm("phxFrontOffice", "phx"))
check("PHX consented", r["consents"]["PHX"]["consented"] is True)
check("still awaiting BOS", r["status"] == "awaiting_consent")
before_notify = len(NOTIFICATIONS)
r, vote_alerts = alerts_during(lambda: tr.consent_trade_request(rid, BOS_OWNER))
check("flips to balloting once every party has consented", r["status"] == "balloting")
new_notifications = NOTIFICATIONS[before_notify:]
check("trc and trc_head are both notified once it's ready for a vote",
      ("role", "trc") in [(n[0], n[1]) for n in new_notifications]
      and ("role", "trc_head") in [(n[0], n[1]) for n in new_notifications])

# ══ ballots ═════════════════════════════════════════════════════════════════════

print("\nballots (3 fixed approvals, not a majority)")
raises("admin without trc can't ballot — a vote isn't administrative", 403,
       lambda: tr.ballot_trade_request(rid, tr.BallotBody(decision="approve", note="fine"), ADMIN))
raises("empty note rejected — ballots judge fairness, need a reason", 422,
       lambda: tr.ballot_trade_request(rid, tr.BallotBody(decision="approve", note="  "), TRC_A))
r = tr.ballot_trade_request(rid, tr.BallotBody(decision="approve", note="Looks fair"), TRC_A)
check("1st approval doesn't ready it", r["status"] == "balloting")
r = tr.ballot_trade_request(rid, tr.BallotBody(decision="reject", note="Lopsided"), TRC_B)
check("a reject doesn't move the approve count", r["status"] == "balloting" and tr._approve_count(r) == 1)
r = tr.ballot_trade_request(rid, tr.BallotBody(decision="approve", note="Changed my mind"), TRC_B)
check("re-voting overwrites, doesn't double-count", tr._approve_count(r) == 2)
r, finalize_alerts = alerts_during(
    lambda: tr.ballot_trade_request(rid, tr.BallotBody(decision="approve", note="Fine by me"), TRC_C))
check("3rd distinct approver readies it", r["status"] == "ready_to_finalize")
r = tr.ballot_trade_request(rid, tr.BallotBody(decision="approve", note="Also fine"), gm("trcD", "trc"))
check("a 4th vote doesn't change ready status", r["status"] == "ready_to_finalize")

# ══ the trc_head role gate itself ═══════════════════════════════════════════════

print("\nrole gate for reject (Depends(require_role(\"trc_head\")))")
raises("a trc-only member can't satisfy trc_head's gate", 403,
       lambda: tr.require_role("trc_head")(TRC_A))
check("trc_head satisfies its own gate", tr.require_role("trc_head")(TRC_HEAD) == TRC_HEAD)
check("admin satisfies trc_head's gate too — same as every other head-power", tr.require_role("trc_head")(ADMIN) == ADMIN)

# ══ finalize / reject ════════════════════════════════════════════════════════════

print("\nfinalize and reject")
for who in (PHX_OWNER, BOS_OWNER, GSW_OWNER):
    tr.consent_trade_request(req3["id"], who)
raises("can't finalize before it's ready", 422,
       lambda: tr.finalize_trade_request(req3["id"], tr.FinalizeBody(), TRC_HEAD))

stale = tr.create_trade_request(body_2team(), PHX_GM)
tr.consent_trade_request(stale["id"], PHX_OWNER)
tr.consent_trade_request(stale["id"], BOS_OWNER)
for who in (TRC_A, TRC_B, TRC_C):
    tr.ballot_trade_request(stale["id"], tr.BallotBody(decision="approve", note="ok"), who)
OWNERSHIP_PROBLEMS["value"] = ["Player 'player-a' is on GSW, not PHX"]
raises("a leg that's moved since creation blocks finalize", 422,
       lambda: tr.finalize_trade_request(stale["id"], tr.FinalizeBody(), TRC_HEAD))
check("a blocked finalize doesn't apply anything", len(APPLIED) == 0)
raises("ownership problems block finalize even with force=True — never overrideable", 422,
       lambda: tr.finalize_trade_request(
           stale["id"], tr.FinalizeBody(force=True, override_reason="ship it anyway"), TRC_HEAD))
check("the force attempt still didn't apply anything", len(APPLIED) == 0)
OWNERSHIP_PROBLEMS["value"] = []

# ── a trade nobody could carry out never gets that far ──
OWNERSHIP_PROBLEMS["value"] = ["Pick 2027 R2 LAC is owned by LAC, not PHX"]
n_items = len(STORE["items"])
raises("proposing a pick the team doesn't own is refused", 422,
       lambda: tr.create_trade_request(body_2team(), PHX_GM))
check("and no request is stored", len(STORE["items"]) == n_items)
OWNERSHIP_PROBLEMS["value"] = []
moved = tr.create_trade_request(body_2team(), PHX_GM)
OWNERSHIP_PROBLEMS["value"] = ["Player 'player-a' is on GSW, not PHX"]
raises("a team can't agree to a trade that can't happen any more", 422,
       lambda: tr.consent_trade_request(moved["id"], PHX_OWNER))
OWNERSHIP_PROBLEMS["value"] = []
tr.consent_trade_request(moved["id"], PHX_OWNER)
tr.consent_trade_request(moved["id"], BOS_OWNER)
OWNERSHIP_PROBLEMS["value"] = ["Player 'player-a' is on GSW, not PHX"]
raises("nor can a TRC member approve one", 422, lambda: tr.ballot_trade_request(
    moved["id"], tr.BallotBody(decision="approve", note="ok"), TRC_A))
r = tr.ballot_trade_request(moved["id"], tr.BallotBody(decision="reject", note="He's been traded"), TRC_A)
check("but a reject still counts", r["ballots"]["trcA"]["decision"] == "reject")
OWNERSHIP_PROBLEMS["value"] = []

# ── a vote changed after the third approval ──
changed = tr.create_trade_request(body_2team(), PHX_GM)
tr.consent_trade_request(changed["id"], PHX_OWNER)
tr.consent_trade_request(changed["id"], BOS_OWNER)
for who in (TRC_A, TRC_B, TRC_C):
    r = tr.ballot_trade_request(changed["id"], tr.BallotBody(decision="approve", note="ok"), who)
check("three approvals make it ready", r["status"] == "ready_to_finalize", r["status"])
r = tr.ballot_trade_request(changed["id"], tr.BallotBody(decision="reject", note="Second thoughts"), TRC_B)
check("switching to reject sends it back to the vote", r["status"] == "balloting", r["status"])
raises("and it can't be finalized on two", 422,
       lambda: tr.finalize_trade_request(changed["id"], tr.FinalizeBody(), TRC_HEAD))
raises("not even forced", 422, lambda: tr.finalize_trade_request(
    changed["id"], tr.FinalizeBody(force=True, override_reason="push it"), TRC_HEAD))
r = tr.ballot_trade_request(changed["id"], tr.BallotBody(decision="approve", note="Fine"), TRC_B)
check("a third approval readies it again", r["status"] == "ready_to_finalize", r["status"])

# ── a head's approval lets any trc member finalize ──
def ready_request(*voters):
    q = tr.create_trade_request(body_2team(), PHX_GM)
    tr.consent_trade_request(q["id"], PHX_OWNER)
    tr.consent_trade_request(q["id"], BOS_OWNER)
    for who in voters:
        q = tr.ballot_trade_request(q["id"], tr.BallotBody(decision="approve", note="ok"), who)
    return q


saved_numbers = dict(STORE.get("trade_numbers", {}))
no_head = ready_request(TRC_A, TRC_B, TRC_C)
check("no head among the approvals: head_approved is False", no_head["head_approved"] is False)
raises("so a trc member can't finalize it", 403,
       lambda: tr.finalize_trade_request(no_head["id"], tr.FinalizeBody(), TRC_A))
r = tr.ballot_trade_request(no_head["id"], tr.BallotBody(decision="reject", note="No"), TRC_HEAD)
check("a head's reject vote doesn't open it up", r["status"] == "ready_to_finalize" and not r["head_approved"])
raises("and a trc member still can't", 403,
       lambda: tr.finalize_trade_request(no_head["id"], tr.FinalizeBody(), TRC_A))
as_admin = ready_request(TRC_A, TRC_B, gm("admin", "admin", "trc"))
check("an admin voting as a trc member isn't a head", as_admin["head_approved"] is False)

with_head, head_alerts = alerts_during(lambda: ready_request(TRC_A, TRC_B, TRC_HEAD))
check("a head among the approvals: head_approved is True", with_head["head_approved"] is True)
check("the sidebar's checks=false list carries it too", next(
    i for i in tr.list_trade_requests(info=TRC_A, checks=False) if i["id"] == with_head["id"])["head_approved"] is True)
check("it is never stored", all("head_approved" not in i for i in STORE["items"]))
LEGAL["value"] = False
raises("a trc member can't finalize an illegal one", 422,
       lambda: tr.finalize_trade_request(with_head["id"], tr.FinalizeBody(), TRC_C))
raises("nor force it, which stays with the head", 403, lambda: tr.finalize_trade_request(
    with_head["id"], tr.FinalizeBody(force=True, override_reason="push it"), TRC_C))
LEGAL["value"] = True
check("nothing applied by any of those", len(APPLIED) == 0)
r = tr.finalize_trade_request(with_head["id"], tr.FinalizeBody(), TRC_C)
check("any trc member can finalize it, even one who didn't vote",
      r["status"] == "finalized" and r["finalized"]["by"] == "trcC")
check("a finished request reads head_approved False", r["head_approved"] is False)
# Leave the count and the numbering as the checks below expect them.
APPLIED.clear()
STORE["trade_numbers"] = saved_numbers

# ── force override: illegal-but-not-stale can be pushed through deliberately ──
LEGAL["value"] = False
illegal = tr.create_trade_request(body_2team(), PHX_GM)
tr.consent_trade_request(illegal["id"], PHX_OWNER)
tr.consent_trade_request(illegal["id"], BOS_OWNER)
for who in (TRC_A, TRC_B, TRC_C):
    tr.ballot_trade_request(illegal["id"], tr.BallotBody(decision="approve", note="ok"), who)
raises("an illegal trade still 422s by default (no force)", 422,
       lambda: tr.finalize_trade_request(illegal["id"], tr.FinalizeBody(), TRC_HEAD))
raises("force=True without a reason 400s — a bare override isn't enough", 400,
       lambda: tr.finalize_trade_request(illegal["id"], tr.FinalizeBody(force=True), TRC_HEAD))
check("still nothing applied", len(APPLIED) == 0)
forced = tr.finalize_trade_request(
    illegal["id"], tr.FinalizeBody(force=True, override_reason="league approved it anyway"), TRC_HEAD)
check("force=True + a reason finalizes an illegal trade", forced["status"] == "finalized")
check("the override reason is recorded in history",
      forced["history"][-1]["override_reason"] == "league approved it anyway")
LEGAL["value"] = True

final = tr.finalize_trade_request(rid, tr.FinalizeBody(), TRC_HEAD)
check("finalize applies the trade for real", len(APPLIED) == 2)
check("status is finalized", final["status"] == "finalized")
check("txn_id recorded", final["finalized"]["txn_id"] == APPLIED[-1]["id"])
# Finalize calls a trade with only warnings legal, so apply_trade must not
# then block on those warnings. It did, and the head got a bare 422 (2026-10-05).
check("finalize lets warnings through to apply_trade, like its own legality check",
      APPLIED[-1]["force_warnings_only"] is True)
check("the #roster-log-nbn-today post isn't relayed (the #transactions post is)",
      APPLIED[-1]["relay_to_roster_log"] is False)
check("numbered at finalization: request #1, finalized second, is trade 53 (26-27 starts after 51)",
      forced["finalized"]["trade_number"] == 52 and final["finalized"]["trade_number"] == 53)
check("the ledger entry carries the same league number as #transactions",
      APPLIED[-1]["description"] == "Trade 53", APPLIED[-1]["description"])
check("the league year is recorded with the number", final["finalized"]["league_year"] == "26-27")
check("#transactions gets the trade card",
      TRADE_POSTS[-1] == "Trade 53 · BOS ⇄ PHX\nBOS receives: Andy Alpha (PHX)\nPHX receives: Ben Bravo (BOS)", TRADE_POSTS[-1:])
check("...and the vote opens under the ledger id", APPLIED[-1]["id"] in VOTES)
raises("a second finalize 409s instead of double-applying", 409,
       lambda: tr.finalize_trade_request(rid, tr.FinalizeBody(), TRC_HEAD))

r, reject_alerts = alerts_during(
    lambda: tr.reject_trade_request(req3["id"], tr.RejectBody(reason="Too lopsided"), TRC_HEAD))
check("trc_head can reject outright, no ballots needed", r["status"] == "rejected")
raises("can't act on an already-rejected request", 409,
       lambda: tr.consent_trade_request(req3["id"], GSW_OWNER))

# ══ withdraw ═══════════════════════════════════════════════════════════════════

print("\nwithdraw")
w, withdraw_alerts = alerts_during(lambda: tr.create_trade_request(body_2team(), PHX_GM))
raises("an uninvolved member can't withdraw", 404,
       lambda: tr.withdraw_trade_request(w["id"], tr.WithdrawBody(), OUTSIDER))
r, more = alerts_during(
    lambda: tr.withdraw_trade_request(w["id"], tr.WithdrawBody(reason="changed our minds"), PHX_GM))
withdraw_alerts += more
check("a party's GM can withdraw", r["status"] == "withdrawn")
raises("can't withdraw an already-terminal request", 409,
       lambda: tr.withdraw_trade_request(w["id"], tr.WithdrawBody(), PHX_OWNER))

print()
# ══ trc-alerts ══════════════════════════════════════════════════════════════════

print("\ntrc-alerts (the committee's Discord channel)")
check("every alert goes to the trc channel", ALERTS and all(c == "trc-chan" for c, _ in ALERTS))
t1 = vote_alerts + finalize_alerts
check("one request: only ready for a vote and ready to finalize — no proposal, votes or ending",
      [t.split(" — ", 1)[1] for t in t1] == ["ready for a vote", "ready to finalize"], t1)
check("titles name the trade by its teams, with no request number",
      t1[0] == "BOS ⇄ PHX trade — ready for a vote" and "#" not in t1[0], t1[0])
agreed = next(e for _, e in ALERTS if e["title"] == t1[0])
check("the ready-for-a-vote post lists each leg", "PHX → BOS" in agreed["fields"][0]["value"]
      or "BOS → PHX" in agreed["fields"][0]["value"], agreed["fields"][0]["value"])
check("rejected and withdrawn requests post nothing",
      not reject_alerts and not withdraw_alerts, (reject_alerts, withdraw_alerts))
check("every inbox notice links to its trade's own page",
      LINKS and all(l and l.startswith("/trades/view/?id=") for l in LINKS), set(LINKS))
check("trc-alerts posts link to the trade's own page",
      all(e["url"].startswith("https://") and "/trades/view/?id=" in e["url"] for _, e in ALERTS if "url" in e),
      [e.get("url") for _, e in ALERTS])
check("no inbox notice shows the request number",
      not any("#" in n[2] for n in NOTIFICATIONS), [n[2] for n in NOTIFICATIONS if "#" in n[2]])
print("\na trade that carries a release")
rel_body = body_2team()
rel_body.releases = {"PHX": ["player-b"]}
rel = tr.create_trade_request(rel_body, PHX_GM)
check("the release is stored on the request", rel["trade"]["releases"] == {"PHX": ["player-b"]})
tr.consent_trade_request(rel["id"], PHX_OWNER)
tr.consent_trade_request(rel["id"], BOS_OWNER)
ready = [e for c, e in ALERTS if e["title"] == "BOS ⇄ PHX trade — ready for a vote"][-1:]
check("the ready-for-a-vote post lists the release", ready and "**PHX releases**: Ben Bravo" in ready[0]["fields"][0]["value"],
      ready and ready[0]["fields"][0]["value"])
for who in (TRC_A, TRC_B, TRC_C):
    tr.ballot_trade_request(rel["id"], tr.BallotBody(decision="approve", note="ok"), who)
BAD_RELEASE = FakeCheck(False, check="trade_release_player-b", message="Ben Bravo has no real contract years left to release")
tr._validate_trade = lambda trade, ctx: [BAD_RELEASE]
raises("a release that can't happen blocks finalize", 422,
       lambda: tr.finalize_trade_request(rel["id"], tr.FinalizeBody(), TRC_HEAD))
raises("even forced", 422, lambda: tr.finalize_trade_request(
    rel["id"], tr.FinalizeBody(force=True, override_reason="push it"), TRC_HEAD))
stored = next(i for i in STORE["items"] if i["id"] == rel["id"])
check("the page gets the fact sheet, so it can show each team's money",
      tr._public_view(stored)["validation"]["fact_sheet"]["teams"]["PHX"]["incoming_salary"] == 1)
check("the page is told why", tr._public_view(stored)["validation"]["release_problems"]
      == ["Ben Bravo has no real contract years left to release"])
tr._validate_trade = lambda trade, ctx: [] if LEGAL["value"] else [FakeCheck(False)]
rel = tr.finalize_trade_request(rel["id"], tr.FinalizeBody(), TRC_HEAD)
check("#transactions gets the release line",
      TRADE_POSTS[-1] == f"Trade {rel['finalized']['trade_number']} · BOS ⇄ PHX\nBOS receives: Andy Alpha (PHX)\n"
                         "PHX receives: Ben Bravo (BOS)\nPHX releases: Ben Bravo", TRADE_POSTS[-1:])

print("\ntrade numbers reset each league year")
LEAGUE_YEAR["value"] = "27-28"
nxt = tr.create_trade_request(body_2team(), PHX_GM)
tr.consent_trade_request(nxt["id"], PHX_OWNER)
tr.consent_trade_request(nxt["id"], BOS_OWNER)
for who in (TRC_A, TRC_B, TRC_C):
    tr.ballot_trade_request(nxt["id"], tr.BallotBody(decision="approve", note="ok"), who)
nxt = tr.finalize_trade_request(nxt["id"], tr.FinalizeBody(), TRC_HEAD)
check("a new league year starts at 1", nxt["finalized"]["trade_number"] == 1 and TRADE_POSTS[-1].startswith("Trade 1 · "))
check("a pick reads the league's way", tr.trc_notify._trade_asset(
    {"type": "pick", "year": 2027, "round": 2, "orig": "ATL"}, {}) == "ATL '27 2nd")

n = len(ALERTS)
tr.trc_notify.DISCORD_TRC_MIRROR_CHANNEL = "mirror-chan"
mirrored = tr.create_trade_request(body_2team(), PHX_GM)
tr.consent_trade_request(mirrored["id"], PHX_OWNER)
tr.consent_trade_request(mirrored["id"], BOS_OWNER)
check("a mirror channel gets the same alert",
      [c for c, _ in ALERTS[n:]] == ["trc-chan", "mirror-chan"] and ALERTS[n][1] == ALERTS[n + 1][1])
tr.trc_notify.DISCORD_TRC_MIRROR_CHANNEL = ""

n = len(ALERTS)
tr.trc_notify.DISCORD_TRC_CHANNEL = ""
quiet = tr.create_trade_request(body_2team(), PHX_GM)
tr.consent_trade_request(quiet["id"], PHX_OWNER)
tr.consent_trade_request(quiet["id"], BOS_OWNER)
check("with the channel unset nothing is sent", len(ALERTS) == n)

# ── who can read requests, and what the parties hear ─────────────────────────
seen = tr.create_trade_request(body_2team(), PHX_GM)
ids = lambda who: {i["id"] for i in tr.list_trade_requests(None, None, who)}
check("a party's GM sees the request", seen["id"] in ids(PHX_GM))
check("the TRC, its head and an admin don't see it before the teams agree",
      not any(seen["id"] in ids(w) for w in (TRC_A, TRC_HEAD, ADMIN)))
check("an outsider doesn't", seen["id"] not in ids(OUTSIDER))
raises("an outsider can't fetch it by id", 404, lambda: tr.get_trade_request(seen["id"], OUTSIDER))
check("a party can fetch it by id", tr.get_trade_request(seen["id"], BOS_OWNER)["id"] == seen["id"])


def team_notes_during(fn):
    before = len(NOTIFICATIONS)
    fn()
    return [(t, text) for kind, t, text in NOTIFICATIONS[before:] if kind == "team"]


notes = team_notes_during(lambda: (tr.consent_trade_request(seen["id"], PHX_OWNER),
                                   tr.consent_trade_request(seen["id"], BOS_OWNER)))
check("both teams hear it went to a vote",
      sorted(t for t, text in notes if "with the TRC for a vote" in text) == ["BOS", "PHX"], notes)
check("they see it once every team has consented", all(seen["id"] in ids(w) for w in (TRC_A, TRC_HEAD, ADMIN)))
notes = team_notes_during(lambda: [tr.ballot_trade_request(
    seen["id"], tr.BallotBody(decision="approve", note="ok"), who) for who in (TRC_A, TRC_B, TRC_C)])
check("both teams hear the TRC approved it",
      sorted(t for t, text in notes if "TRC approved" in text) == ["BOS", "PHX"], notes)
notes = team_notes_during(lambda: tr.finalize_trade_request(seen["id"], tr.FinalizeBody(), TRC_HEAD))
check("both teams hear it's done, with its trade number",
      len(notes) == 2 and all("is done. It's Trade " in text for _, text in notes), notes)

nope = tr.create_trade_request(body_2team(), PHX_GM)
raises("the head can't reject a trade the teams are still talking about", 404,
       lambda: tr.reject_trade_request(nope["id"], tr.RejectBody(reason="Lopsided"), TRC_HEAD))
raises("nor withdraw it", 404, lambda: tr.withdraw_trade_request(nope["id"], tr.WithdrawBody(), ADMIN))
raises("a head on one of its teams can't reject it early either", 409,
       lambda: tr.reject_trade_request(nope["id"], tr.RejectBody(reason="x"), gm("both", "trc_head", "phx")))
tr.consent_trade_request(nope["id"], PHX_OWNER)
tr.consent_trade_request(nope["id"], BOS_OWNER)
notes = team_notes_during(lambda: tr.reject_trade_request(nope["id"], tr.RejectBody(reason="Lopsided"), TRC_HEAD))
check("both teams hear a rejection and why",
      len(notes) == 2 and all("rejected" in text and "Lopsided" in text for _, text in notes), notes)

gone = tr.create_trade_request(body_2team(), PHX_GM)
notes = team_notes_during(lambda: tr.withdraw_trade_request(gone["id"], tr.WithdrawBody(reason="nah"), PHX_OWNER))
check("both teams hear a withdrawal, who and why",
      len(notes) == 2 and all("phxOwner withdrew" in text and "nah" in text for _, text in notes), notes)

print("\nthe list only checks open requests")
opened = tr.create_trade_request(body_2team(), PHX_GM)
tr.consent_trade_request(opened["id"], PHX_OWNER)
tr.consent_trade_request(opened["id"], BOS_OWNER)
CHECKED = []
_real_live_check = tr._live_check
tr._live_check = lambda item: CHECKED.append(item["id"]) or _real_live_check(item)
listed = {i["id"]: i for i in tr.list_trade_requests(info=TRC_HEAD)}
finished = [i for i in listed.values() if i["status"] in tr._TERMINAL_STATUSES]
check("every open request is checked, no finished one is",
      opened["id"] in CHECKED and sorted(CHECKED) == sorted(set(listed) - {i["id"] for i in finished}), CHECKED)
check("a finished request keeps the validation shape, unjudged",
      finished and all(i["validation"]["legal"] is None
                       and set(i["validation"]) == set(listed[opened["id"]]["validation"]) for i in finished))
CHECKED.clear()
light = tr.list_trade_requests(checks=False, info=TRC_HEAD)
check("checks=false lists the same requests without checking any",
      not CHECKED and {i["id"] for i in light} == set(listed) and not any("validation" in i for i in light))
tr._live_check = _real_live_check

# ── counters ──────────────────────────────────────────────────────────────────

print("\ncounters")


def counter(base, *transfers, **extra):
    return tr.CounterBody(transfers=list(transfers), base_version=base, **extra)


NEW_TERMS = (transfer("PHX", "BOS", "player-a"), transfer("BOS", "PHX", "player-c"))
deal = tr.create_trade_request(body_2team(), PHX_GM)
did = deal["id"]
tr.consent_trade_request(did, PHX_OWNER)
raises("a stranger can't counter", 404, lambda: tr.counter_trade_request(did, counter(1, *NEW_TERMS), OUTSIDER))
raises("nor can the TRC head", 404, lambda: tr.counter_trade_request(did, counter(1, *NEW_TERMS), TRC_HEAD))
raises("the same trade in another order isn't a counter", 422,
       lambda: tr.counter_trade_request(did, counter(1, *reversed(body_2team().transfers)), BOS_OWNER))
raises("a counter can't add a team", 422, lambda: tr.counter_trade_request(
    did, counter(1, *body_3team().transfers), BOS_OWNER))
raises("a counter can't tie in an extension", 422, lambda: tr.counter_trade_request(
    did, counter(1, *NEW_TERMS, extension_proposal_id="x"), BOS_OWNER))
check("a refused counter changes nothing", tr.get_trade_request(did, PHX_GM)["consents"]["PHX"]["consented"])

result = {}
notes = team_notes_during(lambda: result.update(tr.counter_trade_request(did, counter(1, *NEW_TERMS), BOS_OWNER)))
check("a counter replaces the terms", result["trade"]["transfers"][1]["assets"][0]["slug"] == "player-c")
check("it is version 2 of the same request", result["version"] == 2 and result["id"] == did)
check("every team has to consent again", not any(c["consented"] for c in result["consents"].values()))
check("every team is told", sorted(t for t, text in notes if "bosOwner countered" in text) == ["BOS", "PHX"], notes)
check("past versions and the chat aren't on the request", not {"versions", "messages"} & set(result))
raises("a counter to terms already replaced is refused", 409,
       lambda: tr.counter_trade_request(did, counter(1, *body_2team().transfers), PHX_GM))
raises("consent to the old terms is refused", 409, lambda: tr.consent_trade_request(did, PHX_GM, version=1))
raises("so is one that names no version", 409, lambda: tr.consent_trade_request(did, PHX_GM))
check("the TRC still can't see it", did not in ids(TRC_A))
tr.consent_trade_request(did, PHX_OWNER, version=2)
r = tr.consent_trade_request(did, BOS_OWNER, version=2)
check("consent to the new terms sends it to the TRC", r["status"] == "balloting" and did in ids(TRC_A))
raises("an agreed trade can't be countered", 409,
       lambda: tr.counter_trade_request(did, counter(2, *body_2team().transfers), PHX_GM))
trc_view = tr.get_trade_request(did, TRC_A)
check("the TRC isn't told there was a counter",
      not {"version", "versions", "messages"} & set(trc_view)
      and [h["action"] for h in trc_view["history"]] == ["consented", "consented", "all_consented"], trc_view["history"])
check("its teams still see all of it", "countered" in [h["action"] for h in tr.get_trade_request(did, PHX_GM)["history"]])

dropped = tr.create_trade_request(body_2team(), PHX_GM)
tr.withdraw_trade_request(dropped["id"], tr.WithdrawBody(), BOS_OWNER)
check("a trade dropped before everyone agreed stays private", dropped["id"] not in ids(TRC_HEAD) and dropped["id"] in ids(PHX_GM))

# ── the chat ──────────────────────────────────────────────────────────────────

print("\nthe trade's thread")
import routers.negotiation as neg  # noqa: E402
READS, TOLD = {}, []
neg._load_reads = lambda: READS
neg._save_json = lambda path, data: None
neg.log_write = lambda info, msg: None
neg.load_members = lambda: {"phxGM": {"roles": ["phx"]}, "bosOwner": {"roles": ["bos"]}, "trcHead": {"roles": ["trc_head"]},
                            "admin": {"roles": ["admin"]}, "outsider": {"roles": ["bkn"]}}
neg.inbox.notify_member = lambda name, text, link=None, **k: TOLD.append((name, text, link))
neg.inbox.mark_read_where = lambda match, username=None: 0

talk = tr.create_trade_request(body_2team(), PHX_GM)
tid = talk["id"]
for label, who in (("a stranger", OUTSIDER), ("the TRC", TRC_A), ("the TRC head", TRC_HEAD), ("an admin", ADMIN)):
    raises(f"{label} can't read it", 404, lambda: neg.get_thread("trade", tid, who))
    raises(f"{label} can't post in it", 404, lambda: neg.post_message("trade", tid, neg.MessageIn(text="hi"), who))
m = neg.post_message("trade", tid, neg.MessageIn(text="Add a second?"), BOS_OWNER)
check("a message carries its author's team", m["teams"] == ["BOS"])
check("only the other team's office is told, without the message",
      [t[0] for t in TOLD] == ["phxGM"] and "Add a second" not in TOLD[0][1], TOLD)
check("the notice opens the trade's page", TOLD[0][2] == f"/trades/view/?id={tid}#chat")
tr.counter_trade_request(tid, counter(1, *NEW_TERMS), PHX_GM)
th = neg.get_thread("trade", tid, BOS_OWNER)
check("the thread tells the story in order", {i["type"] for i in th["items"]} == {"submitted", "message", "resubmitted"}
      and th["items"][0]["type"] == "submitted", th["items"])
last = next(i for i in th["items"] if i["type"] == "resubmitted")
check("a counter says what moved", last["changes"] == [{"sign": "-", "text": "BOS → PHX: Ben Bravo"},
                                                       {"sign": "+", "text": "BOS → PHX: player-c"}], last)
check("the first terms can still be read", "BOS → PHX: Ben Bravo" in th["items"][0]["deal"], th["items"][0])
check("nobody moderates or publishes it", not th["can_moderate"] and not th["can_publish"])
raises("an admin can't publish it", 403, lambda: neg.publish_thread("trade", tid, True, ADMIN))
check("messages aren't on the request itself", "messages" not in tr.get_trade_request(tid, PHX_GM))
tr.consent_trade_request(tid, PHX_GM, version=2)
tr.consent_trade_request(tid, BOS_OWNER, version=2)
raises("the TRC can't read it once it has the trade", 404, lambda: neg.get_thread("trade", tid, TRC_HEAD))
check("the teams can still talk while the TRC votes", neg.get_thread("trade", tid, PHX_GM)["can_post"])
tr.withdraw_trade_request(tid, tr.WithdrawBody(), PHX_GM)
raises("a finished trade's thread is closed", 409, lambda: neg.post_message("trade", tid, neg.MessageIn(text="hi"), PHX_GM))
check("but still readable", neg.get_thread("trade", tid, PHX_GM)["open"] is False)

# ── a note sent with the terms ────────────────────────────────────────────────
import json  # noqa: E402

def noted(note, **kw):
    return tr.TradeRequestCreate(**body_2team().model_dump(), note=note, **kw)

raises("a note over the chat's limit is refused", 422,
       lambda: tr.create_trade_request(noted("x" * (neg.MAX_TEXT + 1)), PHX_GM))
nr: dict = {}   # set inside the lambda below; named here so CI's undefined-name check can see it
notes = team_notes_during(lambda: globals().update(nr=tr.create_trade_request(noted("  Need a wing back  "), PHX_GM)))
nid = nr["id"]
check("both teams' notices quote the note", len(notes) == 2 and all("Need a wing back" in x for _, x in notes), notes)
items = neg.get_thread("trade", nid, BOS_OWNER)["items"]
check("the note is the first message, after the proposal",
      [i["type"] for i in items] == ["submitted", "message"] and items[1]["text"] == "Need a wing back"
      and items[1]["by"] == PHX_GM["name"] and items[1]["teams"] == ["PHX"], items)
# Events are stored to the second, so a counter in the same second as the note
# would sort above it. Nobody types that fast.
st = tr._load_store()
st["items"][tr._find(st, nid)]["messages"][0]["at"] = "2026-01-01T00:00:00.000000+00:00"
tr._save_store(st)
swapped = tr.TradeRequestCreate(**body_2team().model_dump()).transfers[:1]
tr.counter_trade_request(nid, tr.CounterBody(transfers=swapped, base_version=1, note="Just him"), BOS_OWNER)
items = neg.get_thread("trade", nid, PHX_GM)["items"]
check("a counter's note follows the counter", items[-1].get("text") == "Just him" and items[-2]["type"] != "message", items)
tr.consent_trade_request(nid, PHX_GM, version=2)
tr.consent_trade_request(nid, BOS_OWNER, version=2)
seen_by_trc = json.dumps(tr.get_trade_request(nid, TRC_HEAD))
check("the TRC never gets a note", "Need a wing" not in seen_by_trc and "Just him" not in seen_by_trc)
blank = tr.create_trade_request(noted("   "), PHX_GM)
check("a blank note adds no message", len(neg.get_thread("trade", blank["id"], PHX_GM)["items"]) == 1)

if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
