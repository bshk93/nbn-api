"""Regression tests for the PDC free-agency offer pipeline (Phase 2) —
routers.free_agency. Spec: nbn-today/docs/pdc-free-agency-spec.md.

What's worth pinning here is the set of properties that are load-bearing
*because* of a decision, not the CRUD around them:

  * **Submission is final at the team's initiative** (§ 4.3 / D4). No withdraw,
    no post-submit edit — and the only way back is a committee remand, which no
    team can reach for.
  * **Remands are additive and attributed** (§ 4.3a / D14). Two reviewers
    sending the same offer back must not fight over its status or make the team
    guess which note is live.
  * **Nothing is overwritten on resubmit.** Without the frozen prior version,
    "final" is unfalsifiable — nobody can see what changed.
  * **The FFA clock is the only clock the software enforces** (D11), it starts
    on the first *submitted* offer, later offers don't extend it, and expiry is
    computed rather than written — a dead scheduler must not be able to leave a
    player open forever.
  * **A ballot totals exactly 1,000**, its options are the live offers plus
    `NO_SIGNING` (always) and `QO` (RFAs only), and it is a vote rather than an
    administrative action — so an unassigned member cannot cast one.
  * **Finalize archives**, which is what frees a team to bid on the same player
    again in a later round (§ 13.1); unlock puts it back.
  * **Visibility is enforced server-side, per request** (§ 4.5, § 6.1): a `fac`
    member not assigned to a player sees neither the offers nor the ballots, and
    the committee never sees another team's drafts.
  * **The agent stage** (§ 4.7): a claim is exclusive, it is refused when the
    agent's own team is bidding (D21 — the one hard block), and the bar it
    creates on that team is **permanent**, surviving both a release and a
    reopen. Nothing is balloted before the advance, an agent never sees a
    ballot, and `final.path` records the route rather than the actor.

Everything is patched into memory — the endpoint functions are called directly,
so nothing touches fa-*.json in NBS_DATA_DIR and no real validator runs.

    venv/bin/python -m tests.test_fa_offers
"""
from __future__ import annotations

import copy
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
import routers.free_agency as fa  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def stored(offer):
    """The record as saved. Endpoints return a reader's copy of it."""
    return next(o for o in OFFERS if o["id"] == offer["id"])


def raises(name, status, fn):
    try:
        fn()
    except HTTPException as e:
        check(f"{name} → {status}", e.status_code == status)
        return
    check(f"{name} → {status}", False)


# ── in-memory world ───────────────────────────────────────────────────────────

STATE = {"seq": 0, "mode": "closed", "rounds": [], "players": {}}
OFFERS: list = []
BALLOTS: dict = {}

POOL = {
    "curry-stephen": {"class_year": "26-27", "hold_type": "UFA",
                      "prior_salary": 50_000_000, "rfa": False, "qo_amount": None},
    "young-rfa":     {"class_year": "26-27", "hold_type": "RFA",
                      "prior_salary": 4_000_000, "rfa": True, "qo_amount": 5_000_000},
    # Under contract for two more years. `_fa_pool` spans future league years by
    # design — /free-agency's year chips are built from it — so most of the real
    # pool looks like this: 361 of 570 entries on the day this was added.
    "future-ufa":    {"class_year": "28-29", "hold_type": "UFA",
                      "prior_salary": 20_000_000, "rfa": False, "qo_amount": None},
}

MEMBERS = {"facHead": {"roles": ["fac_head"]}, "memberA": {"roles": ["fac"]},
           "memberB": {"roles": ["fac", "phx"]}, "phxOwner": {"roles": ["phx"]},
           "phxGM": {"roles": ["phx"]},
           # § 4.7. `agentA` holds no team, which is the clean case; `agentPhx`
           # owns a team that bids, which is the conflict D21 hard-blocks.
           "agentA": {"roles": ["agent"]}, "agentB": {"roles": ["agent"]},
           "agentPhx": {"roles": ["agent", "phx"]},
           # No team *role*, only a GM tenure — `_member_teams` must still see
           # LAL, which is the half a role-only reading would miss.
           "agentLalGm": {"roles": ["agent"]}, "lalOwner": {"roles": ["lal"]}}

HEAD = {"name": "facHead", "roles": ["fac_head"]}
MEM_A = {"name": "memberA", "roles": ["fac"]}
MEM_B = {"name": "memberB", "roles": ["fac", "phx"]}
UNASSIGNED = {"name": "outsider", "roles": ["fac"]}
PHX_OWNER = {"name": "phxOwner", "roles": ["phx"]}
PHX_GM = {"name": "phxGM", "roles": ["phx"]}
BKN_OWNER = {"name": "bknOwner", "roles": ["bkn"]}
AGENT = {"name": "agentA", "roles": ["agent"]}
AGENT_B = {"name": "agentB", "roles": ["agent"]}
AGENT_PHX = {"name": "agentPhx", "roles": ["agent", "phx"]}
AGENT_LAL_GM = {"name": "agentLalGm", "roles": ["agent"]}
LAL_OWNER = {"name": "lalOwner", "roles": ["lal"]}

CURRENT_TEAM = {"memberB": "PHX", "phxOwner": "PHX", "phxGM": "PHX", "bknOwner": "BKN",
                "agentPhx": "PHX", "agentLalGm": "LAL", "lalOwner": "LAL"}

fa._load_state = lambda: STATE
fa._save_state = lambda s: None
fa._load_offers = lambda: OFFERS
fa._save_offers = lambda o: None
fa._load_ballots = lambda: BALLOTS
fa._save_ballots = lambda b: None
fa._live_pool = lambda: POOL
fa._current_league_year = lambda: "26-27"
fa.load_members = lambda: MEMBERS
fa.log_write = lambda info, msg: None
# Every inbox delivery, as (member, text).
INBOX: list = []
fa.inbox.notify_member = lambda member, text, link=None, **_: INBOX.append((member, text))
OFFER_SHEET_NOTICES: list = []
fa.notify_offer_sheet_received = lambda details: OFFER_SHEET_NOTICES.append(details)
fa._member_current_team = lambda name, members=None: CURRENT_TEAM.get(name)

# The validator is exercised by its own suites (test_signing_eligibility,
# test_signing_method_funding, …). Here it only needs to be *the same call*, so
# it's stubbed to a verdict this suite can steer.
LEGAL = {"legal": True}
fa._validation_ctx = lambda: {"cur_season": "26-27", "bios": {}, "cap_levels": {"26-27": {"cap": 165_000_000}}}
fa._require_validatable = lambda team, player, ctx: None
fa._signing_fact_sheet = lambda *a, **k: {"cap_room": 40_000_000}
fa._compute_team_salary = lambda team, bios, season: 130_000_000
fa._signee_existing_hold = lambda team, player, bios, season: (0, False)


class FakeCheck:
    def __init__(self, passed):
        self.passed = passed

    def model_dump(self):
        return {"check": "cap_room", "passed": self.passed, "level": "error",
                "message": "" if self.passed else "not enough room"}


fa._validate_sign = lambda details, ctx: [FakeCheck(LEGAL["legal"])]

# declare_winner needs an incumbent team for the RFA/offer_sheet branch —
# _build_team_map is real (reads roster CSVs off disk) unless patched here the
# same way every other dependency in this file is. "decl-ufa"/"decl-rfa" are
# used only by the declare_winner tests at the very end of this file (kept
# there, not interleaved here, since opening extra rounds mid-file would shift
# the round numbering ("r1"/"r2") several later tests hardcode).
TEAM_MAP = {"decl-rfa": "MIA"}
fa._build_team_map = lambda: TEAM_MAP

# declare_winner also confirms the player exists via load_player_bios(), the
# real disk-backed loader — patch it too, or "decl-rfa" 404s while a slug that
# happens to be a real NBA player already in player-bios.json (curry-stephen)
# would silently "work" by accident.
BIOS = {"curry-stephen": {}, "young-rfa": {}, "decl-ufa": {}, "decl-rfa": {}, "future-ufa": {}}
fa.load_player_bios = lambda: BIOS

POOL["decl-ufa"] = {"class_year": "26-27", "hold_type": "UFA",
                    "prior_salary": 4_000_000, "rfa": False, "qo_amount": None}
POOL["decl-rfa"] = {"class_year": "26-27", "hold_type": "RFA",
                    "prior_salary": 4_000_000, "rfa": True, "qo_amount": 2_000_000}

# apply_sign/apply_offer_sheet are transactions.py's own reusable slices (same
# shape as apply_trade) — they run the REAL _validate_sign/_run_validation
# dispatch internally, not this file's fa._validate_sign patch above, since
# that dispatch is bound in transactions.py's own module namespace (same trap
# test_poext.py hit for apply_extension). Patching fa.apply_sign/apply_offer_sheet
# directly keeps declare_winner's tests off real cap math and real disk state.
APPLIED_SIGNS: list = []
APPLIED_OFFER_SHEETS: list = []


# Controls what the two fakes below "find" on their next call — empty means
# everything passes. Lets the warning-confirm tests simulate exactly what a
# real apply_sign/apply_offer_sheet failure looks like without touching real
# cap math, mirroring the real functions' own HTTPException shape.
PENDING_CHECKS: list = []


def fake_apply_sign(details, txn_date, info, description="", force=False,
                    force_warnings_only=False, relay_to_roster_log=False):
    failed = [c for c in PENDING_CHECKS if not c["passed"]]
    blocking = [c for c in failed if c["level"] == "error"] if force_warnings_only else failed
    if blocking:
        raise HTTPException(422, {"validation": True, "checks": PENDING_CHECKS, "can_force": True})
    txn = {"id": f"sign{len(APPLIED_SIGNS) + 1}", "type": "sign",
           "details": details.model_dump(), "force_warnings_only": force_warnings_only,
           "relay_to_roster_log": relay_to_roster_log}
    APPLIED_SIGNS.append(txn)
    return txn


def fake_apply_offer_sheet(details, txn_date, info, description="", force=False,
                          force_warnings_only=False, relay_to_roster_log=False):
    failed = [c for c in PENDING_CHECKS if not c["passed"]]
    blocking = [c for c in failed if c["level"] == "error"] if force_warnings_only else failed
    if blocking:
        raise HTTPException(422, {"validation": True, "checks": PENDING_CHECKS, "can_force": True})
    txn = {"id": f"os{len(APPLIED_OFFER_SHEETS) + 1}", "type": "offer_sheet",
           "details": details.model_dump(), "force_warnings_only": force_warnings_only,
           "relay_to_roster_log": relay_to_roster_log}
    APPLIED_OFFER_SHEETS.append(txn)
    return txn


fa.apply_sign = fake_apply_sign
fa.apply_offer_sheet = fake_apply_offer_sheet
# The #fa-news line for a declared signing — nobody posts it by hand.
FA_NEWS_RESULTS: list = []
fa.announce_fa_result = lambda txn: FA_NEWS_RESULTS.append(txn["id"]) or True


def contract(y1="$40,000,000"):
    return fa.ContractIn(type="player", salaries={"26-27": y1}, cap_holds={"27-28": "UFA"})


def make_offer(who, player="curry-stephen", team="PHX", y1="$40,000,000"):
    return fa.create_offer(
        fa.OfferCreate(player=player, team=team, contract=contract(y1),
                       signing_method="cap_space", pitch="Come win here",
                       promises=fa.PromisesIn(mpg=34, playoffs=True, role="starter")),
        who)


# ══ modes and rounds ══════════════════════════════════════════════════════════

print("\nmode + rounds")
raises("bad mode rejected", 422, lambda: fa.set_mode(fa.ModeIn(mode="chaos"), HEAD))
check("starts closed", STATE["mode"] == "closed")
raises("no offers while FA is closed", 422, lambda: make_offer(PHX_OWNER))

fa.set_mode(fa.ModeIn(mode="rounds"), HEAD)
raises("can't open a player before a round exists", 422,
       lambda: fa.set_player_state("curry-stephen", fa.PlayerStateIn(status="open"), HEAD))

r1 = fa.open_round(fa.RoundIn(name="Round 1", closes_at="2026-08-10T17:00:00Z"), HEAD)
check("round 1 minted", r1["id"] == "r1" and r1["number"] == 1)
check("closes_at is carried but advisory", r1["closes_at"] == "2026-08-10T17:00:00Z")

raises("unknown member can't be assigned", 422,
       lambda: fa.set_player_state("curry-stephen",
                                   fa.PlayerStateIn(status="open", subcommittee=["ghost"]), HEAD))

st = fa.set_player_state("curry-stephen",
                         fa.PlayerStateIn(status="open", subcommittee=["memberA", "memberB"]), HEAD)
check("player opened into the current round", st["round_id"] == "r1" and st["status"] == "open")
check("conflicted assignee flagged inline, not refused (§ 4.6)",
      st["conflicts"] == {"memberA": None, "memberB": None})

# ══ drafting ══════════════════════════════════════════════════════════════════

print("\ndrafting (§ 6.0 — the team's role is the one gate, drafting and submitting alike)")
raises("a player who isn't open takes no offers", 422,
       lambda: make_offer(PHX_OWNER, player="young-rfa"))
raises("no team role, no draft", 403, lambda: make_offer(BKN_OWNER, team="PHX"))

o1 = make_offer(PHX_GM)
check("a GM can draft the whole offer", o1["status"] == "draft" and o1["created_by"] == "phxGM")
check("offer number comes from the monotonic seq", o1["number"] == 1)
check("`offer` is exactly a SignDetails payload",
      set(o1["offer"]) == set(fa.SignDetails.model_fields))
check("pitch and promises live outside `offer`",
      o1["pitch"] and o1["promises"]["role"] == "starter")
check("a draft carries no round yet", o1["round_id"] is None)

raises("one live offer per team per player (D5)", 409, lambda: make_offer(PHX_OWNER))
raises("bad promise role rejected", 422, lambda: fa.patch_offer(
    o1["id"], fa.OfferPatch(promises=fa.PromisesIn(role="messiah")), PHX_GM))

fa.patch_offer(o1["id"], fa.OfferPatch(contract=contract("$41,000,000"), pitch="Revised"), PHX_GM)
o1 = stored(o1)
check("draft is editable by any team-role holder",
      o1["offer"]["contract"]["salaries"]["26-27"] == "$41,000,000" and o1["pitch"] == "Revised")

# ══ submit ════════════════════════════════════════════════════════════════════

print("\nsubmit")
raises("another team can't submit your offer — the team comes off the stored offer",
       403, lambda: fa.submit_offer(o1["id"], BKN_OWNER))

LEGAL["legal"] = False
raises("an offer failing an error-level check can't be submitted (no force)", 422,
       lambda: fa.submit_offer(o1["id"], PHX_GM))
check("a rejected submit leaves it a draft", o1["status"] == "draft")
LEGAL["legal"] = True

o1 = fa.submit_offer(o1["id"], PHX_GM)
check("any team-role holder can submit, not just the owner (§ 6.0)",
      o1["status"] == "submitted" and o1["submitted_by"] == "phxGM")
check("round stamped at submit", o1["round_id"] == "r1")
check("validation frozen at submit (§ 5.2)", o1["validation"]["legal"] is True)

raises("no post-submission edit at the team's initiative (§ 4.3)", 409,
       lambda: fa.patch_offer(o1["id"], fa.OfferPatch(pitch="actually…"), PHX_OWNER))
raises("no deleting a submitted offer either", 409, lambda: fa.delete_offer(o1["id"], PHX_OWNER))
raises("and no resubmitting one", 409, lambda: fa.submit_offer(o1["id"], PHX_OWNER))

o2 = make_offer(BKN_OWNER, team="BKN", y1="$38,000,000")
o2 = fa.submit_offer(o2["id"], BKN_OWNER)
check("a second team can offer on the same player", o2["team"] == "BKN")

# ══ visibility ════════════════════════════════════════════════════════════════

print("\nvisibility (§ 4.5, § 6.1)")
check("an unassigned fac member sees no offers on this player",
      fa.list_offers(player="curry-stephen", info=UNASSIGNED) == [])
raises("…and can't open the review page", 403,
       lambda: fa.review_player("curry-stephen", UNASSIGNED))
raises("…nor read the ballots", 403,
       lambda: fa.get_ballots("curry-stephen", UNASSIGNED))
check("an assigned member sees every submitted offer",
      {o["id"] for o in fa.list_offers(player="curry-stephen", info=MEM_A)} == {o1["id"], o2["id"]})
check("the head sees everything", len(fa.list_offers(info=HEAD)) == len(OFFERS))

# A draft the committee must not see.
fa.set_player_state("young-rfa", fa.PlayerStateIn(status="open", subcommittee=["memberA"]), HEAD)
draft_only = make_offer(PHX_OWNER, player="young-rfa")
check("the committee never sees another team's scratch pad",
      fa.list_offers(player="young-rfa", info=MEM_A) == [])
check("but the team sees its own draft",
      [o["id"] for o in fa.list_offers(player="young-rfa", info=PHX_GM)] == [draft_only["id"]])

# ══ remand ════════════════════════════════════════════════════════════════════

print("\nremand (§ 4.3a — now the agent's power, § 4.7 reversing D14)")
raises("an assigned sub-committee member can no longer remand (reverses D14)", 403,
       lambda: fa.remand_offer(o1["id"], fa.RemandIn(note="add a year"), MEM_A))
raises("an unassigned member certainly can't", 403,
       lambda: fa.remand_offer(o1["id"], fa.RemandIn(note="add a year"), UNASSIGNED))
raises("nor an agent who hasn't claimed the player", 403,
       lambda: fa.remand_offer(o1["id"], fa.RemandIn(note="add a year"), AGENT))

# The window has to shut before an agent can take him (§ 4.7 / D20).
raises("…and he can't be claimed while the window is still open", 422,
       lambda: fa.claim_player("curry-stephen", AGENT))
fa.set_player_state("curry-stephen", fa.PlayerStateIn(status="closed"), HEAD)
raises("an agent whose own team is bidding can't be his agent (D21)", 422,
       lambda: fa.claim_player("curry-stephen", AGENT_PHX))
claim = fa.claim_player("curry-stephen", AGENT)
check("the claim records the agent", claim["agent"]["claimed_by"] == "agentA")
check("an agent with no team bars nobody", claim["blocked_teams"] == [])
raises("a second agent gets the holder, not a share", 422,
       lambda: fa.claim_player("curry-stephen", AGENT_B))

raises("a remand still requires a note", 422,
       lambda: fa.remand_offer(o1["id"], fa.RemandIn(note="   "), AGENT))

o1 = fa.remand_offer(o1["id"], fa.RemandIn(note="Add a fourth year"), AGENT)
check("first remand flips it to returned", o1["status"] == "returned")
check("the note is on the record, attributed",
      o1["remands"][0]["by"] == "agentA" and o1["remands"][0]["note"] == "Add a fourth year")
check("an unconflicted remand carries no conflict", o1["remands"][0]["conflict"] is None)

o1 = fa.remand_offer(o1["id"], fa.RemandIn(note="…and trim year 1"), HEAD)
check("a second remand is additive, not a second round-trip",
      len(o1["remands"]) == 2 and o1["status"] == "returned")
check("the head keeps remand everywhere, alongside the agent",
      o1["remands"][1]["by"] == "facHead")

fa.patch_offer(o1["id"], fa.OfferPatch(contract=contract("$44,000,000")), PHX_GM)
check("a returned offer is editable again — by the same people who drafted it",
      stored(o1)["revision"]["offer"]["contract"]["salaries"]["26-27"] == "$44,000,000")
check("…but its terms, which can still win, don't move until it is resubmitted",
      stored(o1)["offer"]["contract"]["salaries"]["26-27"] == "$41,000,000"
      and fa._sign_details(stored(o1)).contract.salaries["26-27"] == "$41,000,000")
seen = next(o for o in fa.review_player("curry-stephen", HEAD)["offers"] if o["id"] == o1["id"])
check("the committee is told a revision is pending, not what it says",
      seen["revision_pending"] is True and "revision" not in seen
      and seen["offer"]["contract"]["salaries"]["26-27"] == "$41,000,000")
check("the team's own list carries it, for the form",
      next(o for o in fa._visible_offers(PHX_OWNER, STATE, OFFERS) if o["id"] == o1["id"])["revision"]
      ["offer"]["contract"]["salaries"]["26-27"] == "$44,000,000")
fa.patch_offer(o1["id"], fa.OfferPatch(pitch="Better pitch"), PHX_OWNER)
check("a second edit adds to the first",
      stored(o1)["revision"]["pitch"] == "Better pitch" and stored(o1)["pitch"] == "Revised"
      and stored(o1)["revision"]["offer"]["contract"]["salaries"]["26-27"] == "$44,000,000")

v1_validation = o1["validation"]
o1 = fa.submit_offer(o1["id"], PHX_OWNER)
check("resubmission bumps the version", o1["version"] == 2 and o1["status"] == "submitted")
check("…and the revision becomes the offer",
      o1["offer"]["contract"]["salaries"]["26-27"] == "$44,000,000" and o1["pitch"] == "Better pitch"
      and "revision" not in stored(o1) and o1["revision_pending"] is False)
check("nothing is overwritten — v1 is frozen whole",
      len(o1["versions"]) == 1
      and o1["versions"][0]["version"] == 1
      and o1["versions"][0]["offer"]["contract"]["salaries"]["26-27"] == "$41,000,000"
      and o1["versions"][0]["validation"] is v1_validation)
check("the outstanding remands are the ones raised against the current version",
      [r for r in o1["remands"] if r["from_version"] >= o1["version"]] == [])

# ══ review ════════════════════════════════════════════════════════════════════

print("\nreview")
rv = fa.review_player("curry-stephen", MEM_A)
check("review lists both submitted offers", len(rv["offers"]) == 2)
check("each offer carries a live revalidation beside its frozen snapshot (§ 5.2)",
      all("revalidation" in o and o["validation"] for o in rv["offers"]))
check("legality unchanged reads as unchanged",
      all(o["legality_changed"] is False for o in rv["offers"]))
check("a UFA's ballot has no QO line, and always a NO_SIGNING line",
      {opt["key"] for opt in rv["ballot_options"]} == {o1["id"], o2["id"], "NO_SIGNING"})
check("per-team exposure is disclosed rather than blocked (§ 5.3, D6)",
      rv["commitments"]["PHX"]["committed_year1"] == 44_000_000
      and rv["commitments"]["PHX"]["room"] == 35_000_000
      and rv["commitments"]["PHX"]["overcommitted"] is True)

# The team's own form shows the same exposure the committee is shown (§ 8.1.5).
# Same helper, same numbers — a second computation here would be the disclosure
# disagreeing with itself.
check("the team side reads the identical figure off the identical helper",
      fa.get_commitment("phx", PHX_GM) == rv["commitments"]["PHX"])
# Overcommitted means bidding more than you can fund. A team with nothing out is
# never overcommitted, however far over the cap it sits — otherwise the team's
# own form (§ 8.1) opens shouting at a team that hasn't bid on anybody.
_salary = fa._compute_team_salary
fa._compute_team_salary = lambda team, bios, season: 300_000_000   # deep over the cap
check("a team over the cap with nothing out is not overcommitted",
      fa._team_commitment("LAL", OFFERS, fa._validation_ctx())["overcommitted"] is False)
check("…but it is the moment it bids anything at all",
      fa._team_commitment("PHX", OFFERS, fa._validation_ctx())["overcommitted"] is True)
fa._compute_team_salary = _salary
raises("another team's exposure isn't readable", 403,
       lambda: fa.get_commitment("PHX", BKN_OWNER))
raises("unknown team rejected rather than scored as $0", 400,
       lambda: fa.get_commitment("ZZZ", PHX_GM))

LEGAL["legal"] = False
rv_illegal = fa.review_player("curry-stephen", MEM_A)
check("an offer that went illegal after submission is badged, not hidden (§ 4.3 #2)",
      all(o["legality_changed"] is True and o["revalidation"]["legal"] is False
          for o in rv_illegal["offers"]))
LEGAL["legal"] = True

rfa_rv = fa.review_player("young-rfa", MEM_A)
check("an RFA's ballot carries the QO line, marked estimated (§ 7.2)",
      any(opt["key"] == "QO" and opt["estimated"] is True and opt["amount"] == 5_000_000
          for opt in rfa_rv["ballot_options"]))

# ══ ballots ═══════════════════════════════════════════════════════════════════

print("\nballots (§ 4.4)")
raises("nothing is balloted before the agent advances the slate (§ 4.7)", 422,
       lambda: fa.cast_ballot("curry-stephen",
                              fa.BallotIn(balls={o1["id"]: 1000}), MEM_A))
adv = fa.advance_player("curry-stephen", fa.AdvanceIn(note="both worth a look"), AGENT)
check("advancing hands over the surviving slate",
      set(adv["advanced"]) == {o1["id"], o2["id"]} and adv["agent"]["advanced_at"])
raises("…and the agent's powers on him end there", 403,
       lambda: fa.remand_offer(o1["id"], fa.RemandIn(note="one more"), AGENT))
raises("advancing twice is refused", 409,
       lambda: fa.advance_player("curry-stephen", fa.AdvanceIn(), HEAD))

raises("an unassigned member can't cast one — a ballot is a vote, not a power", 403,
       lambda: fa.cast_ballot("curry-stephen",
                              fa.BallotIn(balls={"NO_SIGNING": 1000}), UNASSIGNED))
raises("a ballot must total exactly 1,000", 422,
       lambda: fa.cast_ballot("curry-stephen",
                              fa.BallotIn(balls={o1["id"]: 900}), MEM_A))
raises("unknown options are rejected", 422,
       lambda: fa.cast_ballot("curry-stephen",
                              fa.BallotIn(balls={"QO": 1000}), MEM_A))
raises("negative ball counts are rejected", 422,
       lambda: fa.cast_ballot("curry-stephen",
                              fa.BallotIn(balls={o1["id"]: 1100, o2["id"]: -100}), MEM_A))

b_a = fa.cast_ballot("curry-stephen",
                     fa.BallotIn(balls={o1["id"]: 600, o2["id"]: 300, "NO_SIGNING": 100}), MEM_A)
check("a cast ballot records who, when, and zero-free balls",
      b_a["balls"] == {o1["id"]: 600, o2["id"]: 300, "NO_SIGNING": 100} and b_a["updated_at"])
check("an unconflicted ballot carries no conflict", b_a["conflict"] is None)

b_b = fa.cast_ballot("curry-stephen",
                     fa.BallotIn(balls={o1["id"]: 1000}, note="best fit"), MEM_B)
check("a member whose own team is bidding may still ballot — flagged, not blocked (D10)",
      b_b["conflict"] == "PHX")

view = fa.get_ballots("curry-stephen", MEM_A)
check("a sub-committee is transparent to itself, in progress included (§ 4.5)",
      set(view["ballots"]) == {"memberA", "memberB"})
check("nobody outstanding once both have voted", view["outstanding"] == [])

# Revise an offer out from under both cast ballots. Post-advance this is the
# head's to do — the agent is out of it (§ 4.7).
fa.remand_offer(o1["id"], fa.RemandIn(note="drop year 3"), HEAD)
fa.patch_offer(o1["id"], fa.OfferPatch(contract=contract("$46,000,000")), PHX_GM)
o1 = fa.submit_offer(o1["id"], PHX_OWNER)
view = fa.get_ballots("curry-stephen", MEM_A)
check("a ballot cast before a revision is flagged, never voided (§ 4.3a)",
      view["ballots"]["memberA"]["revised_since"] == [o1["id"]]
      and view["ballots"]["memberB"]["revised_since"] == [o1["id"]])
check("…and the ballot itself is untouched",
      view["ballots"]["memberB"]["balls"] == {o1["id"]: 1000})

b_a = fa.cast_ballot("curry-stephen",
                     fa.BallotIn(balls={o1["id"]: 500, o2["id"]: 500}), MEM_A)
check("ballots stay revisable until the head locks",
      b_a["balls"] == {o1["id"]: 500, o2["id"]: 500})
check("…and revisiting one clears its flag, leaving the other member's standing",
      fa.get_ballots("curry-stephen", MEM_A)["ballots"]["memberA"]["revised_since"] == []
      and fa.get_ballots("curry-stephen", MEM_A)["ballots"]["memberB"]["revised_since"] == [o1["id"]])

# A member the head takes off the sub-committee takes their ballot with them.
fa.set_player_state("curry-stephen",
                    fa.PlayerStateIn(status="open", subcommittee=["memberA"]), HEAD)
view = fa.get_ballots("curry-stephen", HEAD)
check("a removed member's ballot is off the board",
      set(view["ballots"]) == {"memberA"} and view["outstanding"] == [])
_ballot_snap = copy.deepcopy(BALLOTS)
_node = fa._ballot_node(_ballot_snap, "curry-stephen", fa._round_id_for(fa._load_state(), "curry-stephen"))
check("…out of the ballots finalize counts",
      set(fa._counted_ballots(_node, ["memberA"])) == {"memberA"})
check("…but still on file",  set(_node["ballots"]) == {"memberA", "memberB"})
check("a locked round keeps the voters it was locked with",
      set(fa._counted_ballots({**_node, "final": {"voters": ["memberA", "memberB"]}}, [])) == {"memberA", "memberB"})
fa.set_player_state("curry-stephen",
                    fa.PlayerStateIn(status="open", subcommittee=["memberA", "memberB"]), HEAD)
check("putting the member back restores it",
      set(fa.get_ballots("curry-stephen", HEAD)["ballots"]) == {"memberA", "memberB"})

# ══ finalize / unlock ═════════════════════════════════════════════════════════

print("\nfinalize + unlock")
o2 = fa.remand_offer(o2["id"], fa.RemandIn(note="we need a team option"), HEAD)
final = fa.finalize_player("curry-stephen", HEAD)
check("a finalize after an advance records the committee route (§ 4.7)",
      final["path"] == "committee")
check("totals are summed and stored, not recomputed on read",
      final["totals"] == {o1["id"]: 1500, o2["id"]: 500})
check("voters and abstentions are on the record",
      final["voters"] == ["memberA", "memberB"] and final["abstained"] == [])
check("an unanswered remand warns at finalize; it never blocks (D15)",
      len(final["outstanding_remands"]) == 1
      and final["outstanding_remands"][0]["offer"] == o2["id"])

raises("ballots are locked after finalize", 409,
       lambda: fa.cast_ballot("curry-stephen",
                              fa.BallotIn(balls={o1["id"]: 1000}), MEM_A))
raises("a remand cannot follow a finalize", 409,
       lambda: fa.remand_offer(o1["id"], fa.RemandIn(note="one more thing"), HEAD))
raises("finalizing twice is refused", 409, lambda: fa.finalize_player("curry-stephen", HEAD))

check("finalize archives the offers", all(stored(o).get("archived_at") for o in [o1, o2]))

# …which is what frees a team to bid on the same player again in a later round.
fa.set_player_state("curry-stephen", fa.PlayerStateIn(status="open"), HEAD)
o3 = make_offer(PHX_OWNER)
check("PHX can offer on the same player again once he's reopened", o3["status"] == "draft")
fa.delete_offer(o3["id"], PHX_OWNER)

fa.set_player_state("curry-stephen", fa.PlayerStateIn(status="closed", round_id="r1"), HEAD)
fa.unlock_player("curry-stephen", HEAD)
check("unlock clears the lock", fa.get_ballots("curry-stephen", HEAD)["final"] is None)
check("…and un-archives the offers that finalize archived",
      o1.get("archived_at") is None and o2.get("archived_at") is None)
check("the undone finalize is kept on the record",
      len(BALLOTS["curry-stephen"]["r1"]["unlocks"]) == 1)

# ══ the FFA clock ═════════════════════════════════════════════════════════════

print("\nFFA clock (§ 4.1 — the only clock the software enforces)")
STATE["mode"] = "ffa"
STATE["players"]["curry-stephen"] = {"status": "closed", "round_id": None,
                                     "subcommittee": ["memberA"], "ffa": None}
OFFERS[:] = [o for o in OFFERS if o["player"] != "curry-stephen"]

check("in FFA every pool player is offerable regardless of status",
      fa._accepts_offers(STATE, "curry-stephen", POOL)[0] is True)

# The pool spans future league years — it is what /free-agency's year chips are
# built from — so "every player in the pool" would otherwise offer a contract to
# someone under contract for two more seasons. This is the one place the bug
# bites hardest, because FFA has no per-player gate to catch it.
ok, why = fa._accepts_offers(STATE, "future-ufa", POOL)
check("…but not one who hasn't reached free agency yet", ok is False)
check("…and the refusal says when he does", "28-29" in why)
raises("no offer on a player still under contract, even in FFA", 422,
       lambda: make_offer(PHX_OWNER, player="future-ufa"))
raises("and the head can't open him for offers either", 422,
       lambda: fa.set_player_state("future-ufa", fa.PlayerStateIn(status="open"), HEAD))
check("an unresolved hold from an older class is still a free agent",
      fa._is_current_fa({"class_year": "25-26"}, "26-27") is True)

f1 = make_offer(PHX_OWNER)
check("a draft does not start the clock",
      (STATE["players"]["curry-stephen"].get("ffa")) is None)

f1 = fa.submit_offer(f1["id"], PHX_OWNER)
ffa = STATE["players"]["curry-stephen"]["ffa"]
check("the first submitted offer starts a 24-hour clock",
      ffa and ffa["started_by_offer"] == f1["id"]
      and (fa._parse_ts(ffa["deadline"]) - fa._parse_ts(ffa["started_at"])) == timedelta(hours=24))
check("the FFA session doubles as the round id, so its ballots get their own bucket",
      f1["round_id"].startswith("ffa-"))

started = ffa["started_at"]
f2 = make_offer(BKN_OWNER, team="BKN")
f2 = fa.submit_offer(f2["id"], BKN_OWNER)
check("a later offer does not extend the clock",
      STATE["players"]["curry-stephen"]["ffa"]["started_at"] == started)

past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
STATE["players"]["curry-stephen"]["ffa"]["deadline"] = past


def _entry_state():
    """The player's entry with the announcement marker stripped — everything
    that decides whether offers are accepted."""
    e = {k: v for k, v in STATE["players"]["curry-stephen"].items() if k != "ffa"}
    e["ffa"] = {k: v for k, v in (STATE["players"]["curry-stephen"]["ffa"] or {}).items()
                if k != "closed_posted"}
    return repr(e)


before = _entry_state()
accepting, reason = fa._accepts_offers(STATE, "curry-stephen", POOL)
fa.get_board()
check("an expired window stops accepting offers", accepting is False and "closed at" in reason)
# Expiry is a comparison, not a write — which is the point. A scheduler that
# dies leaves a player silently open forever; `now >= deadline` cannot. The one
# thing a read may write is `ffa.closed_posted`, the once-only guard on the
# § 9.2 announcement (see `_sweep_ffa_expiry`) — and it is deliberately *not*
# consulted by `_accepts_offers`, so even losing it would re-announce rather
# than reopen the player.
check("observing expiry doesn't change whether the player accepts offers",
      _entry_state() == before)
check("...it only stamps the once-only announcement guard",
      "closed_posted" in (STATE["players"]["curry-stephen"]["ffa"] or {}))
STATE["players"]["curry-stephen"]["ffa"].pop("closed_posted", None)
check("...and expiry is still derived from the deadline, not from that stamp",
      fa._accepts_offers(STATE, "curry-stephen", POOL)[0] is False)

late = make_offer  # a *new* offer from another team is refused past the deadline
OFFERS[:] = [o for o in OFFERS if o["team"] != "BKN"]
raises("no new offers past the deadline", 422, lambda: late(BKN_OWNER, team="BKN"))

f1 = fa.remand_offer(f1["id"], fa.RemandIn(note="add a player option"), HEAD)
fa.patch_offer(f1["id"], fa.OfferPatch(contract=contract("$45,000,000")), PHX_OWNER)
f1 = fa.submit_offer(f1["id"], PHX_OWNER)
check("the FFA window does not gate a revision the committee itself asked for (§ 4.3a)",
      f1["status"] == "submitted" and f1["version"] == 2)

# ══ the window's length is the head's setting (§ 4.1) ═════════════════════════
#
# The property that makes it safe to expose at all: the setting is read in one
# place, `_start_ffa_clock`, and every clock then carries its own deadline. So
# changing it cannot move a deadline a team is already bidding against, and
# shortening it cannot retroactively close a window that is still open. If a
# reader is ever added that consults the setting instead of the stamp, the two
# "already running" checks below are what fails.

print("\nFFA window length (§ 4.1 — the head's setting, never retroactive)")
check("a board starts on the 24-hour default", fa._ffa_window_hours(STATE) == 24)

fa.submit_offer(make_offer(BKN_OWNER, player="young-rfa", team="BKN")["id"], BKN_OWNER)
running = STATE["players"]["young-rfa"]["ffa"]
check("a clock started under the default runs 24 hours",
      (fa._parse_ts(running["deadline"]) - fa._parse_ts(running["started_at"]))
      == timedelta(hours=24))

frozen = running["deadline"]
res = fa.set_ffa_window(fa.FfaWindowIn(hours=48), HEAD)
check("the head sets the length", res["ffa_window_hours"] == 48 and res["previous"] == 24)
check("...and is told how many live clocks it does not touch", res["clocks_unaffected"] == 1)
check("a clock already running keeps the deadline it was stamped with",
      STATE["players"]["young-rfa"]["ffa"]["deadline"] == frozen)

# Shortening is the dangerous direction: read live, a 1-hour setting would close
# every window opened more than an hour ago, retroactively, without a write.
fa.set_ffa_window(fa.FfaWindowIn(hours=1), HEAD)
check("...and shortening the setting cannot retroactively expire it",
      STATE["players"]["young-rfa"]["ffa"]["deadline"] == frozen
      and fa._accepts_offers(STATE, "young-rfa", POOL)[0] is True)
fa.set_ffa_window(fa.FfaWindowIn(hours=48), HEAD)

raises("a window of zero is refused", 422, lambda: fa.set_ffa_window(fa.FfaWindowIn(hours=0), HEAD))
raises("...and one longer than a week", 422, lambda: fa.set_ffa_window(fa.FfaWindowIn(hours=169), HEAD))
check("a refused setting changes nothing", fa._ffa_window_hours(STATE) == 48)

# Every string the league reads names the window *that clock* got, not the
# setting current when it was rendered — otherwise a change mid-round rewrites
# the history of every window that already ran.
STATE["players"]["young-rfa"]["ffa"]["deadline"] = past
accepting, reason = fa._accepts_offers(STATE, "young-rfa", POOL)
check("an expired window is refused naming its own length, not the current setting",
      accepting is False and "24-hour" in reason)

fa.set_player_state("young-rfa", fa.PlayerStateIn(status="open"), HEAD)
check("reopening clears the clock", STATE["players"]["young-rfa"]["ffa"] is None)
# Called directly rather than through another submission: this is the single
# function that reads the setting, and the submit path's own use of it is
# already pinned above.
fa._start_ffa_clock(STATE, "young-rfa", "some-offer", "bknOwner")
fresh = STATE["players"]["young-rfa"]["ffa"]
check("the next clock started runs the new length",
      (fa._parse_ts(fresh["deadline"]) - fa._parse_ts(fresh["started_at"])) == timedelta(hours=48))

check("the label reads off the stamp", fa.ffa_window_label(fresh) == "48-hour")
check("...keeps a fractional window honest",
      fa.ffa_window_label({"started_at": "2026-08-10T00:00:00+00:00",
                           "deadline": "2026-08-10T01:30:00+00:00"}) == "1.5-hour")
check("...and says nothing rather than a wrong number with no stamp",
      fa.ffa_window_label({"deadline": "2026-08-10T01:30:00+00:00"}) == "")

# Back to the default, clock cleared: the board section below reads this player
# as one still taking offers.
fa.set_ffa_window(fa.FfaWindowIn(hours=24), HEAD)
STATE["players"]["young-rfa"]["ffa"] = None

# ══ board ═════════════════════════════════════════════════════════════════════

print("\npublic board (§ 6.1 — the fact that a team is bidding is committee information)")
board = fa.get_board()
blob = repr(board)
check("the board names no team", "PHX" not in blob and "BKN" not in blob)
check("…no dollars, and no offer count", "$" not in blob and "offer_count" not in blob)
check("but it does carry the FFA deadline the league needs to act on",
      board["players"]["curry-stephen"]["ffa_deadline"] == past)
check("and says why a player isn't accepting",
      board["players"]["curry-stephen"]["accepting"] is False)
# Phase 7's ⋯ menu renders `reason` verbatim as its disabled copy. Listing only
# the accepting players would make /free-agency reinvent those strings, and the
# two explanations would drift.
check("every pool player is listed, taking offers or not",
      set(board["players"]) == set(POOL))
check("…a closed one carrying the reason the team's menu shows",
      "24-hour" in board["players"]["curry-stephen"]["reason"])
check("…and an open one carrying none",
      board["players"]["young-rfa"]["accepting"] is True
      and board["players"]["young-rfa"]["reason"] is None)

state_view = fa.get_state(MEM_A)
check("the committee view adds the sub-committee the board withholds",
      state_view["players"]["curry-stephen"]["subcommittee"] == ["memberA"]
      and state_view["players"]["curry-stephen"]["mine"] is True)

# What the dashboard's queue sorts and badges on. `balloted` is the viewer's own
# ballot and leaks nothing; how many *others* have voted is scoped to that
# player's sub-committee (§ 4.5), so it is head-only here.
head_view = fa.get_state(HEAD)
check("a member sees whether they themselves have balloted",
      state_view["players"]["curry-stephen"]["balloted"] is False
      and state_view["players"]["curry-stephen"]["finalized"] is False)
check("how many ballots are in is head-only on the board view (§ 4.5)",
      head_view["players"]["curry-stephen"]["ballots_cast"] == 0
      and "ballots_cast" not in state_view["players"]["curry-stephen"])

# ══ the sub-committee picker (§ 4.6) ══════════════════════════════════════════

print("\nassignment picker")
rv_head = fa.review_player("curry-stephen", HEAD)
check("the picker lists fac members — a head is one of their own committee",
      [a["name"] for a in rv_head["assignable"]] == ["facHead", "memberA", "memberB"])
check("…and flags a conflicted assignee *before* the head confirms",
      {a["name"]: a["conflict"] for a in rv_head["assignable"]}
      == {"facHead": None, "memberA": None, "memberB": "PHX"})
check("a reviewer who isn't the head gets no picker",
      fa.review_player("curry-stephen", MEM_A)["assignable"] == [])

# ══ void / restore (§ 4.3b) ═══════════════════════════════════════════════════
#
# The property under test is that a void is *not a delete and not a remand*: it
# takes the offer out of play through `_is_live` — one gate, so the ballot, the
# exposure figure, the conflict flag and the one-live-offer rule all follow
# without a second rule to keep in step — while leaving the record intact and
# reversible. A remand leaves the bid live and awaiting a team that may have
# nothing to say; that is the gap this fills.

print("\nvoid + restore (§ 4.3b — out of play, not deleted)")
STATE["mode"] = "rounds"
OFFERS[:] = [o for o in OFFERS if o["player"] != "curry-stephen"]
BALLOTS.pop("curry-stephen", None)
fa.open_round(fa.RoundIn(name="void round", close_previous=True), HEAD)
fa.set_player_state("curry-stephen",
                    fa.PlayerStateIn(status="open", subcommittee=["memberA", "memberB"]), HEAD)

vp = fa.submit_offer(make_offer(PHX_OWNER)["id"], PHX_OWNER)
vb = fa.submit_offer(make_offer(BKN_OWNER, team="BKN")["id"], BKN_OWNER)

raises("a void requires a reason — the team can't answer it", 422,
       lambda: fa.void_offer(vp["id"], fa.VoidIn(reason="  "), HEAD))
raises("a sub-committee member may neither remand nor void (\u00a7 4.7)", 403,
       lambda: fa.void_offer(vp["id"], fa.VoidIn(reason="wrong player"), MEM_A))
raises("a draft can't be voided — the committee never saw it", 409,
       lambda: fa.void_offer(draft_only["id"], fa.VoidIn(reason="nope"), HEAD))

before = fa.review_player("curry-stephen", HEAD)
check("both offers are on the ballot before the void",
      {opt["key"] for opt in before["ballot_options"]} == {vp["id"], vb["id"], "NO_SIGNING"})

vp = fa.void_offer(vp["id"], fa.VoidIn(reason="Submitted on the wrong player"), HEAD)
check("void leaves LIVE_STATUSES", vp["status"] == "voided" and fa._is_live(vp) is False)
check("who, when and why are on the record, with the status to come back to",
      vp["void"]["by"] == "facHead"
      and vp["void"]["reason"] == "Submitted on the wrong player"
      and vp["void"]["from_status"] == "submitted")
check("…and it is not a delete — the offer, its terms and its history all stand",
      stored(vp) and vp["offer"]["contract"]["salaries"]["26-27"] == "$40,000,000"
      and vp["history"][-1]["to"] == "voided")

after = fa.review_player("curry-stephen", HEAD)
check("a voided offer is off the ballot",
      {opt["key"] for opt in after["ballot_options"]} == {vb["id"], "NO_SIGNING"})
check("…and out of the offers under review", [o["id"] for o in after["offers"]] == [vb["id"]])
check("…but listed as voided, because an erased bid is what a record is for",
      [o["id"] for o in after["voided_offers"]] == [vp["id"]])
check("the team's exposure drops as if it had never bid",
      "PHX" not in after["commitments"]
      and fa.get_commitment("phx", PHX_GM)["committed_year1"] == 0)
check("…and the conflict it created is gone with it",
      fa._conflict_team("memberB", "curry-stephen", OFFERS) is None)

raises("a voided offer can't be edited", 409,
       lambda: fa.patch_offer(vp["id"], fa.OfferPatch(pitch="please"), PHX_GM))
raises("…or resubmitted", 409, lambda: fa.submit_offer(vp["id"], PHX_OWNER))
raises("…or sent back", 409,
       lambda: fa.remand_offer(vp["id"], fa.RemandIn(note="add a year"), HEAD))
raises("…or voided twice", 409,
       lambda: fa.void_offer(vp["id"], fa.VoidIn(reason="again"), HEAD))

# The whole point: "as if it wasn't submitted" has to include being able to
# submit again. `create_offer`'s one-live-offer rule reads `_is_live`, so this
# falls out of the status rather than needing its own exception.
redo = make_offer(PHX_OWNER, y1="$30,000,000")
check("the team may bid again — the void freed the slot", redo["status"] == "draft")
raises("…and while it holds that slot, the void can't be undone under it", 409,
       lambda: fa.restore_offer(vp["id"], HEAD))
fa.delete_offer(redo["id"], PHX_OWNER)

raises("a sub-committee member can\u2019t undo a void either", 403,
       lambda: fa.restore_offer(vp["id"], MEM_A))
vp = fa.restore_offer(vp["id"], HEAD)
check("restore puts it back to the status it held, not a guessed one",
      vp["status"] == "submitted" and vp["void"] is None)
check("…and it is a live bid again",
      {opt["key"] for opt in fa.review_player("curry-stephen", HEAD)["ballot_options"]}
      == {vp["id"], vb["id"], "NO_SIGNING"})
raises("restoring a live offer is refused", 409, lambda: fa.restore_offer(vp["id"], HEAD))

# A returned offer must come back returned — otherwise the void would silently
# answer the remands against it.
fa.remand_offer(vb["id"], fa.RemandIn(note="trim year 1"), HEAD)
vb = fa.void_offer(vb["id"], fa.VoidIn(reason="BKN withdrew by agreement"), HEAD)
vb = fa.restore_offer(vb["id"], HEAD)
check("a voided remand comes back returned, its notes still unanswered",
      vb["status"] == "returned"
      and [r["note"] for r in vb["remands"] if r["from_version"] >= vb["version"]]
      == ["trim year 1"])

# ── a ballot cast on an offer that is then voided ─────────────────────────────
#
# § 4.3a's rule, applied harder: flagged, never rewritten. Redistributing balls
# nobody redistributed would be the software inventing a vote.
# Ballots need the slate advanced (§ 4.7); the head may do it directly on a
# player no agent has claimed.
fa.advance_player("curry-stephen", fa.AdvanceIn(), HEAD)
fa.cast_ballot("curry-stephen", fa.BallotIn(balls={vp["id"]: 700, vb["id"]: 300}), MEM_A)
vp = fa.void_offer(vp["id"], fa.VoidIn(reason="PHX ruled ineligible"), HEAD)
view = fa.get_ballots("curry-stephen", MEM_A)
check("a ballot with balls on a voided offer is flagged, never rewritten",
      view["ballots"]["memberA"]["voided_since"] == [vp["id"]]
      and view["ballots"]["memberA"]["balls"] == {vp["id"]: 700, vb["id"]: 300})

final = fa.finalize_player("curry-stephen", HEAD)
check("totals are recorded as cast, voided option included",
      final["totals"] == {vp["id"]: 700, vb["id"]: 300})
check("…and the head is told which of them went nowhere",
      final["voided_options"] == [{"offer": vp["id"], "team": "PHX",
                                   "number": vp["number"], "balls": 700}])
check("finalize archives the voided offer with the round it belonged to",
      stored(vp).get("archived_at") == final["locked_at"])
raises("…so a decided player's void can't be undone behind the lock", 409,
       lambda: fa.restore_offer(vp["id"], HEAD))
check("a voided offer archived by finalize drops off the review page",
      fa.review_player("curry-stephen", HEAD)["voided_offers"] == [])
raises("…and an archived offer is refused by name, not as 'not submitted'", 409,
       lambda: fa.void_offer(vb["id"], fa.VoidIn(reason="too late"), HEAD))
fa.unlock_player("curry-stephen", HEAD)
check("unlock un-archives the voided offer too, or restore stays wrongly shut",
      vp.get("archived_at") is None
      and fa.restore_offer(vp["id"], HEAD)["status"] == "submitted")


# ── § 4.1 extending one player's window ──────────────────────────────────────
# The deliberate exception to everything asserted directly above. The setting
# must never reach a running clock; the *head*, naming one player and giving a
# reason, may — and the whole point is that it keeps what the reopen path throws
# away. If these stop holding, extending has silently become a second reopen.
print("\nExtending a window keeps the round, the offers and the ballots")

fa.fa_notify.notify_ffa_extended = lambda *a, **k: None
# Self-contained setup: by this point in the file young-rfa's clock has been
# cleared by the reopen tests, so stamp a fresh one rather than inheriting
# whatever the previous section happened to leave behind.
STATE["mode"] = "ffa"
ext_entry = STATE["players"].setdefault("young-rfa", {})
ext_entry["ffa"] = None
fa._start_ffa_clock(STATE, "young-rfa", "offer-ext", "facHead")
round_before = ext_entry["round_id"]
deadline_before = fa._parse_ts(ext_entry["ffa"]["deadline"])
open_before = len([o for o in OFFERS if o["player"] == "young-rfa" and fa._is_live(o)])

res = fa.extend_ffa_window("young-rfa", fa.FfaExtendIn(hours=6, reason="BKN asked"), HEAD)
after = fa._parse_ts(ext_entry["ffa"]["deadline"])
check("the deadline moves out by exactly the hours given",
      after - deadline_before == timedelta(hours=6))
check("the round id is untouched, so ballots stay in their bucket",
      ext_entry["round_id"] == round_before)
check("offers already submitted are still live",
      len([o for o in OFFERS if o["player"] == "young-rfa" and fa._is_live(o)]) == open_before)
check("a live window reports as extended, not reopened", res["reopened"] is False)
check("the window's stated length grows with it, so no post calls a 30-hour window a 24-hour one",
      ext_entry["ffa"]["window_hours"] == 30)
check("the extension is recorded with who and why",
      ext_entry["ffa"]["extensions"][-1]["by"] == "facHead"
      and ext_entry["ffa"]["extensions"][-1]["reason"] == "BKN asked")

# An expired clock is the case that has no other route back: reopening clears
# the clock *and* mints a new round id, discarding the deliberation.
ext_entry["ffa"]["deadline"] = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
ext_entry["ffa"]["closed_posted"] = fa._now()
check("...and it really is closed first", fa._accepts_offers(STATE, "young-rfa", POOL)[0] is False)
res = fa.extend_ffa_window("young-rfa", fa.FfaExtendIn(hours=6, reason="lapsed overnight"), HEAD)
check("a lapsed window can be revived", res["reopened"] is True)
check("...measured from now, not from the deadline it blew past",
      fa._parse_ts(ext_entry["ffa"]["deadline"]) - datetime.now(timezone.utc)
      > timedelta(hours=5, minutes=30))
check("...and the player accepts offers again",
      fa._accepts_offers(STATE, "young-rfa", POOL)[0] is True)
check("...with the closed-post guard cleared so the second expiry is announced",
      "closed_posted" not in ext_entry["ffa"])
check("...keeping the same round id, unlike a reopen",
      ext_entry["round_id"] == round_before)

raises("a reason is required — it is what every team is shown", 422,
       lambda: fa.extend_ffa_window("young-rfa", fa.FfaExtendIn(hours=6, reason="  "), HEAD))
raises("...as is a positive number of hours", 422,
       lambda: fa.extend_ffa_window("young-rfa", fa.FfaExtendIn(hours=0, reason="x"), HEAD))
raises("a player with no window started has nothing to extend", 422,
       lambda: fa.extend_ffa_window("never-opened", fa.FfaExtendIn(hours=6, reason="x"), HEAD))

# ══ the agent stage (§ 4.7) ═══════════════════════════════════════════════════
#
# The properties worth pinning are the ones a later change could quietly undo:
#
#   * **The bar a claim creates is permanent** — it survives a release and a
#     reopen. Without that, releasing is a way to read every rival's figure and
#     then bid into a field only you have seen, which is the whole reason the
#     conflict check exists.
#   * **The conflict block reads tenure OR role**, not either alone.
#   * **Nothing is balloted before the advance**, gated in the API and not only
#     in the dashboard.
#   * **A head can always act**, on any player, claimed or not — the fallback
#     that keeps the stage from deadlocking when every agent is conflicted out.
#   * **`final.path` reflects the route, not the actor.**

print("\nthe agent stage (§ 4.7)")
STATE["mode"] = "rounds"
OFFERS[:] = [o for o in OFFERS if o["player"] != "curry-stephen"]
BALLOTS.pop("curry-stephen", None)
STATE["players"].pop("curry-stephen", None)
fa.open_round(fa.RoundIn(name="agent round", close_previous=True), HEAD)
fa.set_player_state("curry-stephen",
                    fa.PlayerStateIn(status="open", subcommittee=["memberA"]), HEAD)
ap = fa.submit_offer(make_offer(PHX_OWNER)["id"], PHX_OWNER)
ab = fa.submit_offer(make_offer(BKN_OWNER, team="BKN", y1="$36,000,000")["id"], BKN_OWNER)

check("a player with an open window is not yet ready for an agent",
      fa._agent_stage(STATE, "curry-stephen", POOL, False) == "open")
fa.set_player_state("curry-stephen", fa.PlayerStateIn(status="closed"), HEAD)
check("closing the window puts him on the agents' queue",
      fa._agent_stage(STATE, "curry-stephen", POOL, False) == "awaiting_agent")

# D21 — the one hard block in a spec that otherwise only warns (§ 4.6).
check("the refusal names the team, and it is the server that composes it",
      "PHX has a live offer" in fa._claim_refusal(AGENT_PHX, STATE, "curry-stephen",
                                                  OFFERS, POOL, False))
check("a GM tenure with no team role still counts as a team (§ 4.7)",
      fa._member_teams("agentLalGm") == {"LAL"}
      and fa._member_teams("agentPhx") == {"PHX"})

ac = fa.claim_player("curry-stephen", AGENT_LAL_GM)
check("an agent whose team isn't bidding may claim", ac["agent"]["claimed_by"] == "agentLalGm")
check("…and the claim bars their team from bidding on him",
      [b["team"] for b in ac["blocked_teams"]] == ["LAL"])
check("the stage moves with the claim",
      fa._agent_stage(STATE, "curry-stephen", POOL, False) == "with_agent")

raises("the barred team can't draft an offer on him", 422,
       lambda: make_offer(LAL_OWNER, team="LAL"))

# § 8.1's convention: a team is shown the refusal in the disabled ⋯ menu rather
# than discovering it from a 422 on an offer they've already written. The bar is
# scoped to the team it stops — *which agent claimed whom* is committee
# information, announced on pdc-alerts and nowhere else.
board_lal = fa.get_board(LAL_OWNER)["players"]["curry-stephen"]
check("the barred team is told, on the board, in the server's own words",
      board_lal["accepting"] is False
      and "agentLalGm is an agent and claimed him" in board_lal["your_block"]
      and board_lal["reason"] == board_lal["your_block"])
board_bkn = fa.get_board(BKN_OWNER)["players"]["curry-stephen"]
check("...and nobody else is — not another team",
      board_bkn["your_block"] is None)
check("...nor the public", fa.get_board()["players"]["curry-stephen"]["your_block"] is None)

# The bar is what makes releasing safe to offer at all.
fa.release_player("curry-stephen", AGENT_LAL_GM)
check("a released player goes back on the queue",
      fa._claim_holder(STATE, "curry-stephen") is None
      and fa._agent_stage(STATE, "curry-stephen", POOL, False) == "awaiting_agent")
raises("…but the bar survives the release — the bids have already been read", 422,
       lambda: make_offer(LAL_OWNER, team="LAL"))
fa.set_player_state("curry-stephen", fa.PlayerStateIn(status="open"), HEAD)
raises("…and it survives a reopen too, unlike the claim itself", 422,
       lambda: make_offer(LAL_OWNER, team="LAL"))
fa.set_player_state("curry-stephen", fa.PlayerStateIn(status="closed"), HEAD)

# Visibility: the queue carries a count and nothing else until a claim.
check("an unclaimed player's offers are shut to an agent",
      fa.list_offers(player="curry-stephen", info=AGENT) == [])
raises("…and so is the review page", 403,
       lambda: fa.review_player("curry-stephen", AGENT))
fa.claim_player("curry-stephen", AGENT)
check("claiming opens every offer on him, in full",
      {o["id"] for o in fa.list_offers(player="curry-stephen", info=AGENT)} == {ap["id"], ab["id"]})
check("…and the review page with them",
      len(fa.review_player("curry-stephen", AGENT)["offers"]) == 2)
check("but only on the player they hold",
      fa.list_offers(player="young-rfa", info=AGENT) == [])
raises("an agent never sees a ballot, on any player (§ 4.5)", 403,
       lambda: fa.get_ballots("curry-stephen", AGENT))

# The filter is a void, and the team is told why in the void's own reason.
ab = fa.void_offer(ab["id"], fa.VoidIn(reason="Not competitive; BKN passed"), AGENT)
check("an agent may void on the player they hold",
      ab["status"] == "voided" and ab["void"]["by"] == "agentA")
check("…and the team's answer is the reason, server-composed",
      ab["void"]["reason"] == "Not competitive; BKN passed")
ab = fa.restore_offer(ab["id"], AGENT)
check("restore follows void — the agent can undo their own filter",
      ab["status"] == "submitted")
raises("an agent can't close a player with two live bids (D24)", 409,
       lambda: fa.finalize_player("curry-stephen", AGENT))
ab = fa.void_offer(ab["id"], fa.VoidIn(reason="Not competitive"), AGENT)

ap = fa.set_agent_note(ap["id"], fa.AgentNoteIn(note="Best of the three; wants 3 years"), AGENT)
check("the agent's note travels with the offer",
      ap["agent_note"] == "Best of the three; wants 3 years"
      and ap["agent_note_by"] == "agentA")

raises("an agent can't void on a player they don't hold", 403,
       lambda: fa.void_offer(draft_only["id"], fa.VoidIn(reason="no"), AGENT_B))

# ── the uncontested exit (D24) ────────────────────────────────────────────────
raises("nothing is balloted while he is still with his agent", 422,
       lambda: fa.cast_ballot("curry-stephen", fa.BallotIn(balls={ap["id"]: 1000}), MEM_A))
uncontested = fa.finalize_player("curry-stephen", AGENT)
check("an agent may lock a player they hold and haven't advanced",
      uncontested["locked_by"] == "agentA")
check("…recorded as the uncontested route, not a ballot nobody filled in",
      uncontested["path"] == "agent" and uncontested["totals"] == {})
check("…and it archives like any finalize", stored(ap).get("archived_at") is not None)

# ── advance, and the head's send-back ─────────────────────────────────────────
fa.unlock_player("curry-stephen", HEAD)
adv = fa.advance_player("curry-stephen", fa.AdvanceIn(note="PHX is the only real bid"), AGENT)
check("advancing carries the agent's note to the committee",
      adv["agent"]["note"] == "PHX is the only real bid")
check("the stage moves to the committee",
      fa._agent_stage(STATE, "curry-stephen", POOL, False) == "with_committee")
raises("an agent can't finalize a player they've advanced", 403,
       lambda: fa.finalize_player("curry-stephen", AGENT))

fa.cast_ballot("curry-stephen", fa.BallotIn(balls={ap["id"]: 1000}), MEM_A)
sent = fa.return_to_agent("curry-stephen",
                          fa.ReturnToAgentIn(reason="PHX's year 3 is illegal now"), HEAD)
check("the head can undo an advance", sent["agent"]["advanced_at"] is None
      and fa._agent_stage(STATE, "curry-stephen", POOL, False) == "with_agent")
check("…on the record, with the reason and what it undid",
      sent["agent"]["returns"][0]["reason"] == "PHX's year 3 is illegal now"
      and sent["agent"]["returns"][0]["advanced_by"] == "agentA")
raises("a send-back requires a reason", 422,
       lambda: fa.return_to_agent("curry-stephen", fa.ReturnToAgentIn(reason=" "), HEAD))

view = fa.get_ballots("curry-stephen", MEM_A)
check("a ballot cast before the send-back is flagged, never discarded (§ 4.7)",
      view["ballots"]["memberA"]["returned_since"] is True
      and view["ballots"]["memberA"]["balls"] == {ap["id"]: 1000})
fa.advance_player("curry-stephen", fa.AdvanceIn(), AGENT)
fa.cast_ballot("curry-stephen", fa.BallotIn(balls={ap["id"]: 1000}), MEM_A)
check("…and re-voting clears the member's own flag",
      fa.get_ballots("curry-stephen", MEM_A)["ballots"]["memberA"]["returned_since"] is False)

# ── an empty slate is a finalize, not an advance ──────────────────────────────
fa.return_to_agent("curry-stephen", fa.ReturnToAgentIn(reason="one more look"), HEAD)
fa.void_offer(ap["id"], fa.VoidIn(reason="PHX withdrew"), AGENT)
raises("advancing an empty slate is refused — finalize says it instead", 422,
       lambda: fa.advance_player("curry-stephen", fa.AdvanceIn(), AGENT))

# ── the head's fallback (§ 2) ─────────────────────────────────────────────────
fa.restore_offer(ap["id"], AGENT)
check("the head may act on a player another agent holds",
      fa.remand_offer(ap["id"], fa.RemandIn(note="head override"), HEAD)["status"] == "returned")
STATE["players"]["curry-stephen"].pop("agent", None)
check("…and on one nobody holds at all",
      fa.void_offer(ap["id"], fa.VoidIn(reason="head cleanup"), HEAD)["status"] == "voided")

# ── history endpoint (read-only, independent of the pool) ────────────────────
# A player who has since resigned and left the pool 404s from `review` — this
# is the one route into the same data that doesn't gate on pool membership.
STATE["rounds"] = [{"id": "r1", "number": 1, "name": "Round 1"},
                   {"id": "r2", "number": 2, "name": "Round 2"}]
OFFERS.extend([
    {"id": "hoff1", "number": 501, "player": "gone-fa", "team": "BKN", "round_id": "r1",
     "status": "voided", "version": 1, "submitted_at": "2025-07-01T00:00:00Z",
     "submitted_by": "bknOwner", "created_by": "bknOwner", "archived_at": "2025-07-05T00:00:00Z",
     "void": {"at": "2025-07-03T00:00:00Z", "by": "facHead", "reason": "duplicate",
              "from_status": "submitted"},
     "offer": {"contract": {}}},
    {"id": "hoff2", "number": 502, "player": "gone-fa", "team": "PHX", "round_id": "r2",
     "status": "submitted", "version": 1, "submitted_at": "2025-08-01T00:00:00Z",
     "submitted_by": "phxOwner", "created_by": "phxOwner", "archived_at": "2025-08-05T00:00:00Z",
     "void": None, "offer": {"contract": {}}},
    # Never archived — the round it's in was never finalized. Must stay hidden
    # even from a role that would otherwise pass the gate (§ 4.5's opacity for
    # a round genuinely still in play, not just the pool gate).
    {"id": "hoff3a", "number": 503, "player": "gone-fa", "team": "MIA", "round_id": "r2",
     "status": "submitted", "version": 1, "submitted_at": "2025-08-02T00:00:00Z",
     "submitted_by": "miaOwner", "created_by": "miaOwner", "archived_at": None,
     "void": None, "offer": {"contract": {}}},
    {"id": "hoff3", "number": 504, "player": "gone-fa", "team": "LAL", "round_id": None,
     "status": "draft", "version": 1, "submitted_at": None,
     "submitted_by": None, "created_by": "lalOwner", "archived_at": None,
     "void": None, "offer": {"contract": {}}},
])
BALLOTS["gone-fa"] = {"r2": {"ballots": {}, "final": {
    "locked_at": "2025-08-05T00:00:00Z", "locked_by": "facHead",
    "totals": {"hoff2": 1000}, "path": "committee"}}}

hist = fa.player_history("gone-fa", MEM_A)
check("history covers every round the player was ever in",
      [r["round_id"] for r in hist["rounds"]] == ["r2", "r1"])
check("drafts never appear, even in history",
      all(o["id"] != "hoff3" for r in hist["rounds"] for o in r["offers"]))
check("neither does an offer whose round was never finalized",
      all(o["id"] != "hoff3a" for r in hist["rounds"] for o in r["offers"]))
check("a voided offer stays on the record",
      any(o["id"] == "hoff1" for r in hist["rounds"] for o in r["offers"]))
r2 = next(r for r in hist["rounds"] if r["round_id"] == "r2")
check("the locked ballot totals come back with the round",
      r2["final"]["totals"] == {"hoff2": 1000})
r1 = next(r for r in hist["rounds"] if r["round_id"] == "r1")
check("a round with no lock reports none", r1["final"] is None)

check("any FAC/agent/head role can read it, whether or not they're assigned",
      fa.player_history("gone-fa", AGENT_B)["player"] == "gone-fa")

# ══ declare-winner ════════════════════════════════════════════════════════════
# finalize records ball totals but never names a winner — declare_winner is the
# separate, fac_head-only step that does. Kept at the very end of the file,
# self-contained on its own slugs ("decl-ufa"/"decl-rfa"), rather than
# interleaved with the earlier curry-stephen flow: opening extra rounds
# mid-file would shift the round numbering ("r1"/"r2") the history checks
# just above hardcode.

print("\ndeclare-winner — UFA, an offer wins")
fa.open_round(fa.RoundIn(name="Declare-winner UFA"), HEAD)
fa.set_player_state("decl-ufa", fa.PlayerStateIn(status="open"), HEAD)
du_offer = fa.submit_offer(make_offer(PHX_OWNER, player="decl-ufa", y1="$4,000,000")["id"], PHX_OWNER)
MEMBERS["facHead2"] = {"roles": ["fac_head"]}
INBOX.clear()
fa.finalize_player("decl-ufa", HEAD)
check("finalize asks the other heads to declare, not the one who locked it",
      [m for m, _ in INBOX] == ["facHead2"] and "declare the result" in INBOX[0][1])
check("...and tells the bidders nothing yet — there's no result to tell",
      not any(m == "phxOwner" for m, _ in INBOX))
del MEMBERS["facHead2"]
check("a fresh lock is flagged as needing a result",
      fa.get_state(HEAD)["players"]["decl-ufa"]["needs_result"] is True)
opts = {o["key"]: o for o in fa.get_ballots("decl-ufa", HEAD)["declare_options"]}
check("the head is shown each option and what it writes",
      opts[du_offer["id"]]["writes"] == "sign" and opts["NO_SIGNING"]["writes"] is None)
check("...with no QO for an unrestricted free agent", "QO" not in opts)
check("...and no draw odds on a round locked with no ballots",
      opts[du_offer["id"]]["share"] is None and opts[du_offer["id"]]["refusal"] is None)
INBOX.clear()
raises("a key that wasn't on this round's ballot is rejected", 422,
       lambda: fa.declare_winner("decl-ufa", fa.DeclareWinnerIn(key="not-a-real-offer"), HEAD))
won = fa.declare_winner("decl-ufa", fa.DeclareWinnerIn(key=du_offer["id"]), HEAD)
check("a UFA's winning offer is a plain sign, not an offer sheet",
      len(APPLIED_SIGNS) == 1 and len(APPLIED_OFFER_SHEETS) == 0)
check("signed for the offering team, at the offer's own contract",
      APPLIED_SIGNS[0]["details"]["team"] == "PHX"
      and APPLIED_SIGNS[0]["details"]["contract"]["salaries"] == {"26-27": "$4,000,000"})
check("no warnings here, so nothing needed confirming",
      APPLIED_SIGNS[0]["force_warnings_only"] is False)
check("declare_winner's record matches the applied txn",
      won["winner"]["key"] == du_offer["id"] and won["winner"]["txn_id"] == APPLIED_SIGNS[0]["id"])
check("the winning bidder is told", INBOX == [("phxOwner", "Your offer won: decl-ufa signs with PHX.")])
check("the signing is announced in #fa-news", FA_NEWS_RESULTS == [APPLIED_SIGNS[0]["id"]])
check("...and its embed is relayed, since the #roster-log relay skips bot posts in #fa-news",
      APPLIED_SIGNS[0]["relay_to_roster_log"] is True)
check("once declared, the round no longer needs a result",
      fa.get_state(HEAD)["players"]["decl-ufa"]["needs_result"] is False
      and "declare_options" not in fa.get_ballots("decl-ufa", HEAD))
raises("a winner can't be declared twice for the same round", 409,
       lambda: fa.declare_winner("decl-ufa", fa.DeclareWinnerIn(key=du_offer["id"]), HEAD))
raises("can't declare a winner before finalize", 422,
       lambda: fa.declare_winner("young-rfa", fa.DeclareWinnerIn(key="QO"), HEAD))

print("\ndeclare-winner — RFA: a rival offer must become an offer_sheet, never a sign")
fa.open_round(fa.RoundIn(name="Declare-winner RFA rival"), HEAD)
fa.set_player_state("decl-rfa", fa.PlayerStateIn(status="open"), HEAD)
riv = fa.submit_offer(make_offer(PHX_OWNER, player="decl-rfa", y1="$3,000,000")["id"], PHX_OWNER)
fa.finalize_player("decl-rfa", HEAD)
won = fa.declare_winner("decl-rfa", fa.DeclareWinnerIn(key=riv["id"]), HEAD)
check("a rival's offer on an RFA becomes an offer_sheet, not a completed sign",
      len(APPLIED_OFFER_SHEETS) == 1 and len(APPLIED_SIGNS) == 1)  # the 1 sign is decl-ufa's, above
check("offer_sheet names the rival as offering_team, MIA untouched by this write",
      APPLIED_OFFER_SHEETS[0]["details"]["offering_team"] == "PHX")
check("the offer sheet is announced in #fa-news, its embed relayed",
      FA_NEWS_RESULTS[-1] == APPLIED_OFFER_SHEETS[0]["id"]
      and APPLIED_OFFER_SHEETS[0]["relay_to_roster_log"] is True)
check("MIA is told an offer sheet landed, the same notice the office's entry sends",
      len(OFFER_SHEET_NOTICES) == 1)
check("the winning bidder is told it's an offer sheet MIA can match",
      any(m == "phxOwner" and "MIA has 48 hours to match" in t for m, t in INBOX))

print("\ndeclare-winner — the draw can't land on an option with no balls")
locked = {"totals": {"o1": 700, "NO_SIGNING": 300}}
check("an option with balls can be declared", fa._declare_refusal("o1", locked) is None)
check("one with none can't", fa._declare_refusal("o2", locked) is not None)
check("a round locked with no ballots allows any option",
      fa._declare_refusal("o2", {"totals": {}}) is None)

print("\ndeclare-winner — warning-level checks need explicit confirmation, never silent")
fa.open_round(fa.RoundIn(name="Declare-winner warning-confirm"), HEAD)
fa.set_player_state("decl-ufa", fa.PlayerStateIn(status="open"), HEAD)
w_offer = fa.submit_offer(make_offer(PHX_OWNER, player="decl-ufa", y1="$5,000,000")["id"], PHX_OWNER)
fa.finalize_player("decl-ufa", HEAD)
PENDING_CHECKS[:] = [{"check": "sign_not_minimum", "passed": False, "level": "warning", "message": "double check"}]
before = len(APPLIED_SIGNS)
raises("a warning-only failure asks for confirmation instead of writing", 422,
       lambda: fa.declare_winner("decl-ufa", fa.DeclareWinnerIn(key=w_offer["id"]), HEAD))
check("nothing was applied on the unconfirmed attempt", len(APPLIED_SIGNS) == before)
confirmed = fa.declare_winner("decl-ufa", fa.DeclareWinnerIn(key=w_offer["id"], confirm_warnings=True), HEAD)
check("confirmed declare-winner actually applied it", len(APPLIED_SIGNS) == before + 1)
check("the applied txn shows the warning was consciously cleared",
      APPLIED_SIGNS[-1]["force_warnings_only"] is True)
check("the winner record reflects the confirmed call", confirmed["winner"]["txn_id"] == APPLIED_SIGNS[-1]["id"])

print("\ndeclare-winner — a real error is never confirmable, confirm_warnings or not")
fa.open_round(fa.RoundIn(name="Declare-winner error-confirm"), HEAD)
fa.set_player_state("decl-ufa", fa.PlayerStateIn(status="open"), HEAD)
e_offer = fa.submit_offer(make_offer(PHX_OWNER, player="decl-ufa", y1="$6,000,000")["id"], PHX_OWNER)
fa.finalize_player("decl-ufa", HEAD)
PENDING_CHECKS[:] = [{"check": "sign_hard_cap", "passed": False, "level": "error", "message": "over the cap"}]
before = len(APPLIED_SIGNS)
raises("a real error blocks with no confirm_warnings escape hatch", 422,
       lambda: fa.declare_winner("decl-ufa", fa.DeclareWinnerIn(key=e_offer["id"], confirm_warnings=True), HEAD))
check("still nothing applied", len(APPLIED_SIGNS) == before)
PENDING_CHECKS[:] = []

print("\ndeclare-winner — RFA: a QO that was never extended is refused")
fa.open_round(fa.RoundIn(name="Declare-winner RFA QO"), HEAD)
fa.set_player_state("decl-rfa", fa.PlayerStateIn(status="open"), HEAD)
fa.finalize_player("decl-rfa", HEAD)
before_signs = len(APPLIED_SIGNS)
raises("accept_qo refuses a QO with no record on the bio", 422,
       lambda: fa.declare_winner("decl-rfa", fa.DeclareWinnerIn(key="QO"), HEAD))
check("nothing was applied", len(APPLIED_SIGNS) == before_signs)

print("\ndeclare-winner — NO_SIGNING leaves no transaction at all")
fa.open_round(fa.RoundIn(name="Declare-winner NO_SIGNING"), HEAD)
fa.set_player_state("decl-rfa", fa.PlayerStateIn(status="open"), HEAD)
fa.finalize_player("decl-rfa", HEAD)
before_signs, before_sheets = len(APPLIED_SIGNS), len(APPLIED_OFFER_SHEETS)
won = fa.declare_winner("decl-rfa", fa.DeclareWinnerIn(key="NO_SIGNING"), HEAD)
check("no sign or offer_sheet gets applied", len(APPLIED_SIGNS) == before_signs
      and len(APPLIED_OFFER_SHEETS) == before_sheets)
check("the record still shows what was decided, with no txn_id",
      won["winner"]["key"] == "NO_SIGNING" and won["winner"]["txn_id"] is None)

print("\nunlock refuses while the declared signing is on the ledger")
import routers.transactions as _txns  # noqa: E402
_txns._load_transactions = lambda: APPLIED_SIGNS + APPLIED_OFFER_SHEETS
fa.unlock_player("decl-rfa", HEAD)
check("NO_SIGNING wrote nothing, so it unlocks freely",
      fa._ballot_node(fa._load_ballots(), "decl-rfa", fa._round_id_for(fa._load_state(), "decl-rfa"))["final"] is None)
fa.open_round(fa.RoundIn(name="Declare-winner unlock"), HEAD)
fa.set_player_state("decl-ufa", fa.PlayerStateIn(status="open"), HEAD)
u_offer = fa.submit_offer(make_offer(PHX_OWNER, player="decl-ufa", y1="$4,500,000")["id"], PHX_OWNER)
fa.finalize_player("decl-ufa", HEAD)
fa.declare_winner("decl-ufa", fa.DeclareWinnerIn(key=u_offer["id"]), HEAD)
raises("a signing still on the ledger blocks the unlock", 409,
       lambda: fa.unlock_player("decl-ufa", HEAD))
APPLIED_SIGNS.pop()
fa.unlock_player("decl-ufa", HEAD)
check("once the office deleted the entry, unlock goes through",
      fa._ballot_node(fa._load_ballots(), "decl-ufa", fa._round_id_for(fa._load_state(), "decl-ufa"))["final"] is None)

print("\namend — the head enters the terms a Discord negotiation ended on")
fa.finalize_player("decl-ufa", HEAD)   # close out the round the unlock reopened
fa.open_round(fa.RoundIn(name="Amend"), HEAD)
fa.set_player_state("decl-ufa", fa.PlayerStateIn(status="open"), HEAD)
am = fa.submit_offer(make_offer(PHX_OWNER, player="decl-ufa", y1="$4,000,000")["id"], PHX_OWNER)
agreed = fa.AmendIn(contract=contract("$4,600,000"), signing_method="cap_space",
                    note="agreed in Discord 10/4")
raises("a note saying where it was agreed is required", 422,
       lambda: fa.amend_offer(am["id"], fa.AmendIn(**{**agreed.model_dump(), "note": "  "}), HEAD))
LEGAL["legal"] = False
raises("terms that fail a rule check are refused", 422, lambda: fa.amend_offer(am["id"], agreed, HEAD))
check("...and the offer is untouched", am["version"] == 1
      and am["offer"]["contract"]["salaries"] == {"26-27": "$4,000,000"})
LEGAL["legal"] = True
INBOX.clear()
out = fa.amend_offer(am["id"], agreed, HEAD)
check("the new terms apply at once, as a new version",
      out["version"] == 2 and out["status"] == "submitted"
      and out["offer"]["contract"]["salaries"] == {"26-27": "$4,600,000"})
check("the old terms stay on record", out["versions"][0]["version"] == 1
      and out["versions"][0]["offer"]["contract"]["salaries"] == {"26-27": "$4,000,000"})
check("who, when and why are recorded", out["amendments"][0]["by"] == "facHead"
      and out["amendments"][0]["note"] == "agreed in Discord 10/4")
check("the pitch and promises stay the team's", out["pitch"] == "Come win here")
check("the team is told", [m for m, _ in INBOX] == ["phxOwner"] and "agreed in Discord 10/4" in INBOX[0][1])

fa.remand_offer(am["id"], fa.RemandIn(note="Year 1 is short"), HEAD)
out = fa.amend_offer(am["id"], fa.AmendIn(**{**agreed.model_dump(), "note": "settled on $4.6M"}), HEAD)
check("amending a sent-back offer answers the remand",
      out["status"] == "submitted" and out["version"] == 3
      and not [r for r in out["remands"] if r["from_version"] >= out["version"]])
check("...without freezing a version twice", [v["version"] for v in out["versions"]] == [1, 2])

fa.finalize_player("decl-ufa", HEAD)
raises("a finalized player's offer can't be amended", 409, lambda: fa.amend_offer(am["id"], agreed, HEAD))

# ══ a player who leaves the pool with bids on him ═════════════════════════════
# Marked retired after he was nominated (Chris Paul and Bojan Bogdanovic,
# 2026-10). He can't be signed, so he must not sit in the agent queue, and his
# bids must stay reachable so the head can void them out of the teams'
# commitments. Once they are voided he is history.

print("\nleft the pool — retired after nomination")
POOL["retiring-ufa"] = {"class_year": "26-27", "hold_type": "UFA",
                        "prior_salary": 2_000_000, "rfa": False, "qo_amount": None}
BIOS["retiring-ufa"] = {}
fa.open_round(fa.RoundIn(name="Retiring"), HEAD)
fa.set_player_state("retiring-ufa", fa.PlayerStateIn(status="open"), HEAD)
ro = fa.submit_offer(make_offer(PHX_OWNER, player="retiring-ufa", y1="$2,500,000")["id"], PHX_OWNER)
del POOL["retiring-ufa"]
BIOS["retiring-ufa"] = {"retired": True}

lp = fa.get_state(HEAD)["players"]["retiring-ufa"]
check("he is out of the agent queue", lp["stage"] == "left_pool")
check("…and flagged for the head to void his bids", lp["needs_void"] is True)
rv_lp = fa.review_player("retiring-ufa", HEAD)
check("his review is still served, saying why he left",
      rv_lp["left_pool"] == "retired" and [o["id"] for o in rv_lp["offers"]] == [ro["id"]])
check("the bid still counts against PHX until it is voided",
      "PHX" in rv_lp["commitments"])
fa.void_offer(ro["id"], fa.VoidIn(reason="Player retired"), HEAD)
check("once voided he no longer needs the head",
      fa.get_state(HEAD)["players"]["retiring-ufa"]["needs_void"] is False)
raises("…and his review is history again", 404,
       lambda: fa.review_player("retiring-ufa", HEAD))
check("a pool player's review carries no left_pool flag",
      fa.review_player("young-rfa", HEAD)["left_pool"] is None)

# ── A voided FA contract reopens the player ─────────────────────────────────
# McGowens, Dec 2026: the board awarded MIA a two-way, it was voided under
# § 2.2, and he sat closed with an expired clock so no team could offer again.
print("\nreopen after void")
saved_mode = STATE["mode"]
STATE["mode"] = "ffa"
STATE["players"]["voided-ufa"] = {
    "status": "closed", "round_id": "ffa-old", "subcommittee": [],
    "ffa": {"started_at": "2026-12-03T00:00:00+00:00", "deadline": "2026-12-05T00:00:00+00:00"}}
BALLOTS["voided-ufa"] = {"ffa-old": {"ballots": {}, "final": {"winner": {"key": "x", "txn_id": "won-txn"}}}}
check("a void of some other contract leaves him alone",
      fa.reopen_after_void("voided-ufa", "older-txn", HEAD) is False
      and STATE["players"]["voided-ufa"]["status"] == "closed")
check("a void with no contract id leaves him alone",
      fa.reopen_after_void("voided-ufa", None, HEAD) is False)
check("voiding the contract the board awarded reopens him",
      fa.reopen_after_void("voided-ufa", "won-txn", HEAD) is True)
vp = STATE["players"]["voided-ufa"]
check("...open, with the expired clock cleared", vp["status"] == "open" and vp["ffa"] is None)
check("...and the history says why", "voided" in STATE["history"][-1].get("reason", ""))
check("a player the board never saw is left alone",
      fa.reopen_after_void("nobody-ufa", "won-txn", HEAD) is False)
STATE["mode"] = "closed"
STATE["players"]["voided-ufa"]["status"] = "closed"
check("nothing reopens while free agency is closed",
      fa.reopen_after_void("voided-ufa", "won-txn", HEAD) is False)
STATE["mode"] = saved_mode

print("\n" + ("=" * 40))
if FAILS:
    print(f"FAILURES: {FAILS}")
    sys.exit(1)
print("ALL PASS")
