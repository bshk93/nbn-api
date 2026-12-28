"""Extend-and-trades (§ 6.2): a PO-EXT proposal and a TRC request that only
happen together. routers/extend_and_trade.py, nbn-api/docs/extend-and-trade.md.

Pinned here:

  * The extension can't be submitted without its trade, or before every team
    has consented, and the TRC isn't asked until the player has agreed.
  * An agreed extension writes nothing on its own. Finalizing the trade writes
    both, and if either half fails neither is on the books.
  * If one half dies so does the other; a reopened vote brings the trade back.
  * New contract terms undo every consent.
  * The trade is checked before the extension reaches the ledger, so its own
    six-month freeze can't block it.
  * Cap position is judged on the team he is going to.

The stores hand out copies, as the real files do, so a change that isn't saved
fails here. Nothing touches NBS_DATA_DIR.

    venv/bin/python -m tests.test_extend_and_trade
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
from picks_conveyance import registry, seed_store  # noqa: E402
import routers.extend_and_trade as ent  # noqa: E402
import routers.poext as poext  # noqa: E402
import routers.trade_requests as tr  # noqa: E402
import routers.transactions as tx  # noqa: E402
from routers.transactions import CheckResult, TradeAsset, TradeIn, TradeTransfer  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{f' — {extra}' if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


def raises(name, status, fn, says=""):
    try:
        fn()
    except HTTPException as e:
        check(f"{name} → {status}", e.status_code == status and says in str(e.detail), (e.status_code, e.detail))
        return
    check(f"{name} → {status}", False, "nothing raised")


# ── the real apply, on files in a temp folder ─────────────────────────────────

def moves(*legs):
    return [TradeTransfer(from_team=a, to_team=b, assets=[TradeAsset(type="player", slug=s)]) for a, b, s in legs]


def ext_details():
    return tx.ExtensionDetails(
        player="star", team="SAS", kind="extend_and_trade", submitted_date="2026-12-20",
        contract=tx.ContractIn(type="player", salaries={"27-28": "$20,000,000", "28-29": "$21,000,000"},
                               cap_holds={}))


def test_apply():
    print("-- the extension and the trade are written together --")
    names = ("DATA_DIR", "PICKS_FILE", "TRADING_BLOCK_FILE", "TEAM_STATE_FILE", "TRADE_EXCEPTIONS_FILE",
             "TRANSACTIONS_FILE", "CAP_LEVELS_FILE", "PLAYER_BIOS_FILE", "load_player_bios", "save_player_bios",
             "load_team_state", "load_trade_exceptions", "_run_validation", "_describe_pick_claims",
             "_apply_trade", "notify_transaction", "_build_team_map")
    saved = {n: getattr(tx, n) for n in names}
    schedule = tx.odds_refresh.schedule
    pick_files = registry.REGISTRY_FILE, seed_store.DEFAULT_OUT
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        tx.DATA_DIR = d
        registry.REGISTRY_FILE, seed_store.DEFAULT_OUT = d / "registry.json", d / "tree.json"
        for n in names[1:8]:
            setattr(tx, n, d / n.lower())
        bios = {"star": {"salaries": {"26-27": "$10,000,000"}, "cap_holds": {}}}
        tx.PLAYER_BIOS_FILE.write_text(json.dumps(bios))
        tx.TRANSACTIONS_FILE.write_text("[]")
        (d / "sas-roster.csv").write_text("SLUG\nstar\n")
        (d / "lal-roster.csv").write_text("SLUG\n")
        before = {f.name: f.read_text() for f in d.iterdir()}
        tx.load_player_bios = lambda: json.loads(tx.PLAYER_BIOS_FILE.read_text())
        tx.save_player_bios = lambda b: tx.PLAYER_BIOS_FILE.write_text(json.dumps(b))
        tx.load_team_state = tx.load_trade_exceptions = lambda: {}
        tx._describe_pick_claims = lambda details: None
        tx.odds_refresh.schedule = lambda: None
        tx._build_team_map = lambda: {"star": "SAS" if "star" in (d / "sas-roster.csv").read_text() else "LAL"}
        posted, seen, fail = [], [], {"trade": False, "ext": None}
        tx.notify_transaction = lambda txn, forced=None, relay_to_roster_log=False: posted.append(
            (txn["type"], relay_to_roster_log))

        def validate(kind, details, ctx):
            seen.append((kind, len(json.loads(tx.TRANSACTIONS_FILE.read_text())), "with_trade" in ctx))
            if kind == "extension" and fail["ext"]:
                return [CheckResult(check="x", passed=False, level=fail["ext"], message="m")]
            return []
        tx._run_validation = validate

        def move(details, date, info, txn_id):
            (d / "sas-roster.csv").write_text("SLUG\n")
            (d / "lal-roster.csv").write_text("SLUG\nstar\n")
            if fail["trade"]:
                raise OSError("disk full")
            return ["LAL", "SAS"]
        tx._apply_trade = move
        t_in = TradeIn(transfers=moves(("SAS", "LAL", "star")))

        def go(**kw):
            return tx.apply_trade(t_in, "2026-12-25", {"name": "t"}, description="Trade 60",
                                  force_warnings_only=True, extension=ext_details(), **kw)

        def files():
            return {f.name: f.read_text() for f in d.iterdir()}
        try:
            fail["ext"] = "error"
            raises("an extension that fails its checks stops the trade", 422, go)
            raises("...forced or not", 422, lambda: go(force=True))
            check("...with nothing written", files() == before)

            fail.update(ext=None, trade=True)
            try:
                go()
                check("a trade that fails halfway raises", False)
            except OSError:
                check("a trade that fails halfway takes the extension back too", files() == before)
            check("nothing was announced", posted == [])

            fail["trade"] = False
            seen.clear()
            txn = go()
            ledger = json.loads(tx.TRANSACTIONS_FILE.read_text())
            check("both are on the ledger, the extension first",
                  [x["type"] for x in ledger] == ["extension", "trade"], ledger)
            check("the trade names the extension's entry", txn["extension_txn_id"] == ledger[0]["id"])
            check("the extension is the sending team's, announced today",
                  ledger[0]["details"]["team"] == "SAS" and ledger[0]["details"]["announced_date"] == "2026-12-25")
            check("both are checked before either is on the ledger",
                  seen == [("trade", 0, False), ("extension", 0, True)], seen)
            check("the new years are on his contract",
                  tx.load_player_bios()["star"]["salaries"].get("27-28") == "$20,000,000")
            check("the extension is relayed to #roster-log, the trade left to its own post",
                  posted == [("extension", True), ("trade", False)], posted)
        finally:
            for n, v in saved.items():
                setattr(tx, n, v)
            tx.odds_refresh.schedule = schedule
            registry.REGISTRY_FILE, seed_store.DEFAULT_OUT = pick_files


def test_payer():
    print("\n-- cap position is judged on the team he goes to --")
    saved = tx._compute_team_salary_ex_holds
    tx._compute_team_salary_ex_holds = lambda team, bios, season: {"SAS": 100, "LAL": 200}[team]
    bios = {"star": {"salaries": {"27-28": "$10"}, "cap_holds": {}},
            "role": {"salaries": {"27-28": "$7"}, "cap_holds": {}},
            "back": {"salaries": {"27-28": "$30"}, "cap_holds": {}},
            "held": {"salaries": {"27-28": "$50"}, "cap_holds": {"27-28": "UFA"}}}
    try:
        check("an ordinary extension: his own team, without him",
              tx._extension_payer(ext_details(), {"bios": bios}, "27-28") == ("SAS", 90))
        with_trade = TradeIn(transfers=moves(("SAS", "LAL", "star"), ("SAS", "LAL", "role"),
                                             ("SAS", "LAL", "held"), ("LAL", "SAS", "back")))
        check("an extend-and-trade: the other team after the trade, a free-agent hold not counted",
              tx._extension_payer(ext_details(), {"bios": bios, "with_trade": with_trade}, "27-28")
              == ("LAL", 200 + 7 - 30))
    finally:
        tx._compute_team_salary_ex_holds = saved


# ── the workflow, in memory ───────────────────────────────────────────────────

DB = {}
BLANK = {"requests": {"seq": 0, "items": []}, "proposals": [], "state": {"seq": 0, "players": {}}, "votes": {}}
MEMBERS = {"sasGM": {"roles": ["sas"]}, "lalGM": {"roles": ["lal"]}, "head": {"roles": ["poext_head"]},
           "agent": {"roles": ["agent"]}, "voter": {"roles": ["poext"]}}
SAS, LAL = {"name": "sasGM", "roles": ["sas"]}, {"name": "lalGM", "roles": ["lal"]}
HEAD, AGENT = {"name": "head", "roles": ["poext_head"]}, {"name": "agent", "roles": ["agent"]}
VOTER = {"name": "voter", "roles": ["poext"]}
TRC_HEAD = {"name": "trcHead", "roles": ["trc_head"]}
TRCS = [{"name": f"trc{i}", "roles": ["trc"]} for i in range(3)]
APPLIED, TOLD, NEWS = [], [], []
EXT_CHECKS: list = []


def patch_world():
    def store(mod, load, save, key):
        setattr(mod, load, lambda: copy.deepcopy(DB[key]))
        setattr(mod, save, lambda v: DB.__setitem__(key, copy.deepcopy(v)))
    store(tr, "_load_store", "_save_store", "requests")
    store(poext, "_load_proposals", "_save_proposals", "proposals")
    store(poext, "_load_state", "_save_state", "state")
    store(poext, "_load_votes", "_save_votes", "votes")
    for mod in (tr, poext):
        mod.log_write = lambda info, msg: None
        mod.league_today_str = lambda: "2026-12-25"
        mod._validation_ctx = lambda: {"cur_season": "26-27", "bios": {}, "cap_levels": {}}
    tr.is_front_office = lambda info, team: False
    tr._require_trade_validatable = lambda body, ctx: None
    tr._build_team_map = tr._load_conveyance_store_for_shadow_check = lambda: {}
    tr.load_picks = lambda: []
    tr._trade_fact_sheet = lambda trade, ctx: {}
    tr._validate_trade = lambda trade, ctx: []
    tr._trade_leg_ownership_problems = lambda *a, **k: []
    tr._trade_ownership_problems_now = lambda trade: []
    tr.season_clock.current_season = lambda: "26-27"
    poext._build_team_map = lambda: {"star": "SAS", "role": "SAS"}
    poext.load_members = tr.load_members = lambda: MEMBERS
    poext._member_teams = lambda name: [r.upper() for r in MEMBERS.get(name, {}).get("roles", []) if len(r) == 3]
    poext._player_display_name = lambda slug: slug
    poext._negotiation = lambda slug, proposal=None: ("26-27", "expiring")
    for mod in (poext, ent):
        mod._require_validatable = lambda team, player, ctx: None
        mod._extension_fact_sheet = lambda details, ctx: {"cap_team": "LAL" if ctx.get("with_trade") else "SAS"}
        mod._validate_extension = lambda details, ctx: list(EXT_CHECKS)
    tx._run_validation = lambda kind, details, ctx: list(EXT_CHECKS)
    tx._validation_ctx = lambda: {}
    poext._refuse_unlock_over_txn = lambda txn_id: None
    poext.apply_extension = lambda *a, **k: APPLIED.append(("extension alone", None)) or {"id": "alone"}

    def apply_trade(details, date, info, *, extension=None, **kw):
        APPLIED.append(("trade", extension))
        return {"id": "t1", **({"extension_txn_id": "e1"} if extension else {})}
    tr.apply_trade = apply_trade
    ib = tr.inbox
    ib.notify_team = lambda team, text, link=None, **_: TOLD.append((team, text))
    ib.notify_role = lambda role, text, link=None, **_: TOLD.append((role, text))
    ib.notify_roles = lambda roles, text, link=None, **_: TOLD.extend((r, text) for r in roles)
    ib.notify_member = lambda who, text, link=None, **_: TOLD.append((who, text))
    for fn in ("extension", "trade_update", "trade_proposed", "trade_consented", "trade_changed"):
        setattr(ent.fo_hooks, fn, lambda *a, **k: None)
    tr.trc_notify._alert = lambda build: build()
    tr.trade_votes.post_trade = lambda item, n, txn_id: True
    tr.trc_notify.load_player_bios = lambda: {"star": {"name": "STAR, SAM"}}
    ent.poext_notify._alert = lambda build: build()
    ent.poext_notify._news = lambda slug, text, ping=None: NEWS.append((text, ping))
    ent.poext_notify.load_player_bios = lambda: {"star": {"name": "STAR, SAM"}}


def terms(y1="$20,000,000"):
    return poext.ProposalContract(salaries={"27-28": y1, "28-29": "$21,000,000"})


def draft(player="star", kind="extend_and_trade"):
    return poext.create_proposal(poext.ProposalCreate(player=player, team="SAS", kind=kind, contract=terms()), SAS)


def propose(p, who=SAS, legs=(("SAS", "LAL", "star"), ("LAL", "SAS", "back"))):
    return tr.create_trade_request(tr.TradeRequestCreate(transfers=moves(*legs), extension_proposal_id=p["id"]), who)


def req():
    return DB["requests"]["items"][-1]


def prop():
    return DB["proposals"][-1]


def final():
    return DB["votes"]["star"][prop()["id"]]["final"]


def fresh():
    DB.clear()
    DB.update(copy.deepcopy(BLANK))
    for x in (APPLIED, TOLD, NEWS, EXT_CHECKS):
        x.clear()


def consented():
    fresh()
    p = draft()
    r = propose(p)
    for who in (SAS, LAL):
        tr.consent_trade_request(r["id"], who)
    return p, r


def to_vote(accept=1000):
    p, r = consented()
    poext.submit_proposal(p["id"], SAS)
    poext.claim_player("star", AGENT)
    poext.advance_player("star", {"note": ""}, AGENT)
    poext.assign_subcommittee("star", {"subcommittee": ["voter"]}, HEAD)
    poext.cast_vote("star", poext.VoteIn(balls={"accept": accept, "reject": 1000 - accept}), VOTER)
    return p, r


def agreed():
    p, r = to_vote()
    poext.finalize_player("star", poext.FinalizeBody(), HEAD)
    return p, r


def ballots(r):
    for t in TRCS:
        tr.ballot_trade_request(r["id"], tr.BallotBody(decision="approve", note="fair"), t)


def test_happy_path():
    print("\n-- from draft to done --")
    fresh()
    p = draft()
    raises("no trade yet, so it can't be submitted", 422, lambda: poext.submit_proposal(p["id"], SAS), "trade first")
    raises("another team can't tie it to a trade", 403, lambda: propose(p, LAL))
    raises("a trade that doesn't move him", 422, lambda: propose(p, legs=(("SAS", "LAL", "role"),)))
    check("a refused trade leaves nothing behind", not DB["requests"]["items"] and not prop().get("trade_request_id"))
    v = draft("role", "veteran")
    raises("an ordinary extension can't be tied to one", 422, lambda: propose(v), "extend-and-trade")
    DB["proposals"].pop()
    r = propose(p)
    check("the request carries the terms", req()["extension"]["contract"]["salaries"]["27-28"] == "$20,000,000")
    check("...and not the raw field", "extension_proposal_id" not in req()["trade"])
    check("its checks are on the request, judged on the team he goes to",
          r["validation"]["extension"]["fact_sheet"] == {"cap_team": "LAL"})
    raises("one trade at a time", 409, lambda: propose(p))
    raises("a tied draft can't be deleted", 409, lambda: poext.delete_proposal(p["id"], SAS))
    raises("...or change kind", 409,
           lambda: poext.patch_proposal(p["id"], poext.ProposalPatch(kind="veteran"), SAS))
    tr.consent_trade_request(r["id"], SAS)
    raises("not before every team consents", 422, lambda: poext.submit_proposal(p["id"], SAS), "LAL")
    TOLD.clear()
    tr.consent_trade_request(r["id"], LAL)
    check("then it waits on the extension", req()["status"] == "awaiting_extension")
    check("the TRC hasn't been told", not any(w.startswith("trc") for w, _ in TOLD), TOLD)
    check("the sending team is told to submit", any(w == "SAS" and "submit" in t for w, t in TOLD))
    raises("the TRC can't vote yet", 422, lambda: tr.ballot_trade_request(
        r["id"], tr.BallotBody(decision="approve", note="x"), TRCS[0]))

    p, r = to_vote()
    seen = next(x for x in poext.list_proposals(info=HEAD) if x["id"] == p["id"])
    check("the proposal shows its trade", seen["trade"]["status"] == "awaiting_extension"
          and seen["trade"]["to_team"] == "LAL")
    TOLD.clear()
    EXT_CHECKS.append(CheckResult(check="w", passed=False, level="warning", message="m"))
    raises("a warning still asks the head first", 422,
           lambda: poext.finalize_player("star", poext.FinalizeBody(), HEAD), "can_confirm")
    check("...and changes nothing", prop()["status"] == "submitted" and req()["status"] == "awaiting_extension")
    poext.finalize_player("star", poext.FinalizeBody(confirm_warnings=True), HEAD)
    EXT_CHECKS.clear()
    check("agreed: nothing written, nothing public", APPLIED == [] and NEWS == [], (APPLIED, NEWS))
    check("the proposal waits on its trade", prop()["status"] == "agreed"
          and prop()["awaiting_trade"]["request_id"] == r["id"] and final()["txn_id"] is None)
    check("now the TRC votes", req()["status"] == "balloting" and any(w == "trc" for w, _ in TOLD))
    raises("no second extension meanwhile", 409, draft)
    ballots(r)
    EXT_CHECKS.append(CheckResult(check="e", passed=False, level="error", message="m"))
    raises("an extension gone illegal blocks the trade, forced or not", 422, lambda: tr.finalize_trade_request(
        r["id"], tr.FinalizeBody(force=True, override_reason="x"), TRC_HEAD), "no longer passes")
    EXT_CHECKS.clear()
    tr.finalize_trade_request(r["id"], tr.FinalizeBody(), TRC_HEAD)
    check("one apply, with the extension in it",
          len(APPLIED) == 1 and APPLIED[0][0] == "trade" and APPLIED[0][1].player == "star", APPLIED)
    check("both records say so", req()["finalized"]["extension_txn_id"] == "e1" and final()["txn_id"] == "e1"
          and not prop()["awaiting_trade"] and not final()["awaiting_trade"])
    check("then it's public, once", len(NEWS) == 1 and "SAS" in NEWS[0][0] and "LAL" in NEWS[0][0], NEWS)
    raises("a done trade can't have its vote reopened", 409, lambda: poext.unlock_player("star", HEAD))


def test_new_terms():
    print("\n-- new terms need consent again --")
    p, r = consented()
    poext.patch_proposal(p["id"], poext.ProposalPatch(pitch="Come win"), SAS)
    check("a new pitch doesn't", req()["status"] == "awaiting_extension"
          and req()["extension"]["pitch"] == "Come win")
    TOLD.clear()
    poext.patch_proposal(p["id"], poext.ProposalPatch(contract=terms("$22,000,000")), SAS)
    check("a new salary does", req()["status"] == "awaiting_consent"
          and not any(c["consented"] for c in req()["consents"].values()))
    check("every team is asked", {w for w, _ in TOLD} == {"SAS", "LAL"}, TOLD)
    check("the old agreement date is gone", tr._agreed_date(req()) is None)
    raises("so it can't be submitted", 422, lambda: poext.submit_proposal(p["id"], SAS))

    p, r = to_vote()
    poext.remand_proposal(p["id"], {"note": "more"}, HEAD)
    poext.patch_proposal(p["id"], poext.ProposalPatch(contract=terms("$25,000,000")), SAS)
    check("an edit to a returned one waits for the resubmit", req()["status"] == "awaiting_extension")
    poext.submit_proposal(p["id"], SAS)
    check("the resubmit asks every team again", req()["status"] == "awaiting_consent"
          and req()["extension"]["contract"]["salaries"]["27-28"] == "$25,000,000")
    poext.cast_vote("star", poext.VoteIn(balls={"accept": 1000}), VOTER)
    raises("the player can't agree until they have", 409,
           lambda: poext.finalize_player("star", poext.FinalizeBody(), HEAD), "consent")
    raises("an old page can't consent to the terms it was opened on", 409,
           lambda: tr.consent_trade_request(r["id"], SAS), "changed")
    for who in (SAS, LAL):
        tr.consent_trade_request(r["id"], who, version=req()["version"])
    poext.finalize_player("star", poext.FinalizeBody(), HEAD)
    check("then the player can", req()["status"] == "balloting" and tr._agreed_date(req()) is not None)


def test_one_half_dies():
    print("\n-- if one half dies, so does the other --")
    p, r = to_vote(accept=0)
    poext.finalize_player("star", poext.FinalizeBody(), HEAD)
    check("the player says no: the trade closes", prop()["status"] == "rejected" and req()["status"] == "withdrawn"
          and req()["withdrawn"]["cause"] == "extension")
    poext.unlock_player("star", HEAD)
    check("reopening the vote reopens the trade", prop()["status"] == "submitted"
          and req()["status"] == "awaiting_extension" and req()["withdrawn"] is None)
    poext.void_proposal(p["id"], {"reason": "mistake"}, HEAD)
    check("a void closes it too", req()["status"] == "withdrawn" and "mistake" in req()["withdrawn"]["reason"])
    poext.restore_proposal(p["id"], HEAD)
    check("and a restore reopens it", req()["status"] == "awaiting_extension" and prop()["status"] == "submitted")
    tr.withdraw_trade_request(r["id"], tr.WithdrawBody(reason="cold feet"), LAL)
    check("a withdrawn trade voids the proposal", prop()["status"] == "voided"
          and "cold feet" in prop()["void"]["reason"])
    raises("which can't be restored without it", 409, lambda: poext.restore_proposal(p["id"], HEAD))
    check("...and stays voided", prop()["status"] == "voided")

    p, r = consented()
    tr.withdraw_trade_request(r["id"], tr.WithdrawBody(), LAL)
    check("a draft just comes loose", prop()["status"] == "draft" and prop()["trade_request_id"] is None)
    r2 = propose(p)
    check("and can be tied to another trade", prop()["trade_request_id"] == r2["id"])

    p, r = agreed()
    ballots(r)
    poext.unlock_player("star", HEAD)
    check("reopening an agreed vote takes the trade back from the TRC", req()["status"] == "awaiting_extension"
          and req()["ballots"] == {} and prop()["status"] == "submitted" and not prop().get("awaiting_trade"))
    poext.finalize_player("star", poext.FinalizeBody(), HEAD)
    tr.reject_trade_request(r["id"], tr.RejectBody(reason="lopsided"), TRC_HEAD)
    check("the TRC says no: the agreed extension lapses", prop()["status"] == "lapsed"
          and not prop()["awaiting_trade"] and "lopsided" in final()["lapsed"]["reason"])
    check("nothing was ever written or made public", APPLIED == [] and NEWS == [])
    raises("a lapsed one can't be reopened", 409, lambda: poext.unlock_player("star", HEAD))
    check("the team can propose again", draft()["status"] == "draft")


def test_ordinary_extension():
    print("\n-- an ordinary extension is untouched --")
    fresh()
    p = draft(kind="veteran")
    poext.submit_proposal(p["id"], SAS)
    poext.claim_player("star", AGENT)
    poext.advance_player("star", {"note": ""}, AGENT)
    poext.assign_subcommittee("star", {"subcommittee": ["voter"]}, HEAD)
    poext.cast_vote("star", poext.VoteIn(balls={"accept": 1000}), VOTER)
    poext.finalize_player("star", poext.FinalizeBody(), HEAD)
    check("it's written on the spot, and public", APPLIED == [("extension alone", None)] and len(NEWS) == 1)


def main():
    test_apply()
    test_payer()
    patch_world()
    for fn in (test_happy_path, test_new_terms, test_one_half_dies, test_ordinary_extension):
        fn()
    print()
    if FAILS:
        print(f"FAILED: {FAILS}")
        return 1
    print("EXTEND-AND-TRADE TESTS PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
