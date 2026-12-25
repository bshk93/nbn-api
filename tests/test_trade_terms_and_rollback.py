"""What a trade can say about a pick, the deadline and free-agent holds, and
that a trade failing halfway leaves nothing behind.

Before 2026-12-24 bad pick terms (a protection on a pick already in a swap, a
fallback pick the team didn't own, one swap claim sent to two teams) were
accepted and then failed quietly as the trade was applied, after the players
had moved.

Hermetic: synthetic years, temp files.

    venv/bin/python -m tests.test_trade_terms_and_rollback
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402

from picks_conveyance import registry, seed_store  # noqa: E402
from routers import transactions as tx  # noqa: E402
from routers.txn import picks as px  # noqa: E402

FAILS = []


def check(name, cond, detail=None):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def row(year, rnd, orig, owner=None, **kw):
    return {"YEAR": str(year), "ROUND": str(rnd), "ORIG": orig, "OWNER": owner or orig,
            "PLAYER": "", "PICK": "", "FROZEN": "", **kw}


def ref(year, rnd, orig):
    return {"year": year, "round": rnd, "orig": orig}


# ATL and BOS hold their own picks; CHI's and DAL's 2098 1sts are in a swap.
INDEX = {(int(r["YEAR"]), int(r["ROUND"]), r["ORIG"]): r for r in [
    row(2098, 1, "ATL"), row(2098, 2, "ATL"), row(2098, 1, "BOS"), row(2098, 2, "BOS"),
    row(2098, 1, "CHI"), row(2098, 1, "DAL"), row(2099, 1, "ATL"), row(2099, 2, "ATL"),
]}
STORE = {
    "picks": [{**ref(*k), "conveyance": {"type": "swap", "group": "sg"} if k[2] in ("CHI", "DAL")
               else {"type": "settled", "team": r["OWNER"]}} for k, r in INDEX.items()],
    "swap_groups": {"sg": {"members": [ref(2098, 1, "CHI"), ref(2098, 1, "DAL")],
                           "priority": ["CHI", "DAL"]}},
}


def pick(year, rnd, orig, **kw):
    return {"type": "pick", "year": year, "round": rnd, "orig": orig, **kw}


def trade(*legs, **kw):
    return tx.TradeIn(transfers=[{"from_team": a, "to_team": b, "assets": assets}
                                 for a, b, assets in legs], **kw)


def terms(*legs):
    return px._pick_term_problems(trade(*legs), INDEX, STORE)


def protections(*legs):
    return px._pick_protection_problems(trade(*legs), STORE, INDEX)


def refused(name, problems, words):
    check(name, len(problems) == 1 and words in problems[0], problems)


def test_protections():
    print("\n-- a protection has to fit the pick it's on --")
    for rnd, good, bad in ((1, (1, 29), (0, -3, 30, 99)), (2, (31, 59), (10, 30, 60))):
        for n in good:
            check(f"round {rnd}, {n}: allowed",
                  protections(("ATL", "NYK", [pick(2098, rnd, "ATL", protection=n)])) == [])
        for n in bad:
            refused(f"round {rnd}, {n}: refused",
                    protections(("ATL", "NYK", [pick(2098, rnd, "ATL", protection=n)])), f"not {n}")
    refused("a pick in a swap can't take one",
            protections(("CHI", "NYK", [pick(2098, 1, "CHI", protection=5)])), "part of a swap")


def test_terms():
    print("\n-- swap partners, fallbacks and shared claims --")
    check("a plain pick is fine", terms(("ATL", "NYK", [pick(2098, 1, "ATL")])) == [])
    check("a swap partner with one free pick is fine",
          terms(("ATL", "NYK", [pick(2098, 1, "ATL", swap_with="BOS")])) == [])
    refused("a partner with no pick", terms(("ATL", "NYK", [pick(2098, 1, "ATL", swap_with="MIA")])),
            "MIA has no")
    refused("a partner whose pick is in a swap",
            terms(("ATL", "NYK", [pick(2098, 1, "ATL", swap_with="DAL")])), "DAL has no")
    refused("the receiver as partner", terms(("ATL", "BOS", [pick(2098, 1, "ATL", swap_with="BOS")])),
            "can't be the swap partner")
    refused("a protection and a swap together",
            terms(("ATL", "NYK", [pick(2098, 1, "ATL", swap_with="BOS", protection=5)])), "can't carry")

    def ladder(*fallback, top=5):
        return terms(("ATL", "NYK", [pick(2098, 1, "ATL", ladder_protect_top=top,
                                          ladder_fallback=list(fallback))]))
    check("a fallback the team owns is fine", ladder(ref(2099, 2, "ATL")) == [])
    refused("one it doesn't own", ladder(ref(2098, 2, "BOS")), "doesn't hold fallback pick")
    refused("one that isn't a pick", ladder(ref(2150, 2, "ATL")), "not found")
    refused("none at all", ladder(), "no fallback picks")
    refused("a protection covering the whole round", ladder(ref(2099, 2, "ATL"), top=30), "not 30")

    refused("one swap claim to two teams",
            terms(("CHI", "NYK", [pick(2098, 1, "CHI")]), ("CHI", "LAL", [pick(2098, 1, "DAL")])),
            "one swap claim")
    check("both picks of the claim to one team is fine",
          terms(("CHI", "NYK", [pick(2098, 1, "CHI"), pick(2098, 1, "DAL")])) == [])


def test_ladders():
    print("\n-- a protection with fallbacks ties up its picks until it's settled --")
    registry.save_registry({**registry._empty(), "ladders": [{
        "id": "l1", "from": "ATL", "to": "BOS",
        "steps": [{"year": 2098, "round": 1, "protect_top": 10},
                  {"year": 2099, "round": 1, "protect_top": 5}],
        "fallback": {"picks": [ref(2099, 2, "ATL")]}}]})
    try:
        for slot, tied in (("", True), ("7", True), ("21", False)):
            index = {**INDEX, (2098, 1, "ATL"): row(2098, 1, "ATL", PICK=slot)}
            check(f"2098 pick {'not drafted yet' if not slot else f'landed {slot}'}: "
                  f"later picks {'tied up' if tied else 'free'}",
                  ((2099, 1, "ATL") in px._all_ladder_keys(index)) == tied)
    finally:
        registry.save_registry(registry._empty())


def test_unrecorded():
    print("\n-- after saving, the pick records have to show the trade --")
    d = trade(("ATL", "NYK", [pick(2098, 1, "ATL")]))
    check("still with the old team: reported", len(px._unrecorded_pick_problems(d, set(), STORE)) == 1)
    after = {**STORE, "picks": [{**ref(2098, 1, "ATL"), "conveyance": {"type": "settled", "team": "NYK"}}]}
    check("with the new team: fine", px._unrecorded_pick_problems(d, set(), after) == [])
    check("no rebuilt records: reported", len(px._unrecorded_pick_problems(d, set(), None)) == 1)


def test_deadline():
    print("\n-- § 4.5: no trades after the deadline until the season ends --")
    cal, saved_file = tx.season_calendar, tx.BRACKETS_FILE
    saved = cal.trade_deadline, cal.draft_days
    cal.trade_deadline = lambda s: "2027-02-11"
    cal.draft_days = lambda s: ["2027-06-24"]
    tx.BRACKETS_FILE = TMP / "brackets.csv"
    try:
        def run(day, agreed=None):
            return [c.passed for c in tx._check_trade_deadline(
                trade(("ATL", "BOS", [])), {"txn_date": day, "agreed_date": agreed})]
        check("on deadline day", run("2027-02-11") == [])
        check("the day after", run("2027-02-12") == [False])
        check("agreed by the deadline, finished later", run("2027-02-13", "2027-02-11") == [True])
        check("agreed after it", run("2027-02-13", "2027-02-12") == [False])
        tx.BRACKETS_FILE.write_text("SEASON,ROUND,WINNER\n26-27,4,\n25-26,4,BOS\n")
        check("Finals not decided", run("2027-06-10") == [False])
        tx.BRACKETS_FILE.write_text("SEASON,ROUND,WINNER\n26-27,4,ATL\n")
        check("Finals decided", run("2027-06-15") == [])
        tx.BRACKETS_FILE.unlink()
        check("draft night", run("2027-06-24") == [])
        cal.trade_deadline = lambda s: None
        check("no deadline set", run("2027-03-01") == [])
    finally:
        (cal.trade_deadline, cal.draft_days), tx.BRACKETS_FILE = saved, saved_file


def test_sign_and_trade_timing():
    print("\n-- § 3.14: a sign-and-trade has to be done before opening night --")
    cal = tx.season_calendar
    saved = cal.opening_night
    cal.opening_night = lambda s: "2026-10-20" if s == "26-27" else None
    try:
        def run(day, agreed=None, sat=True):
            return [c.passed for c in tx._check_sign_and_trade_timing(
                trade(("ATL", "BOS", []), is_sign_and_trade=sat), {"txn_date": day, "agreed_date": agreed})]
        check("the day before", run("2026-10-19") == [True])
        check("opening night", run("2026-10-20") == [False])
        check("agreed before, finished after", run("2026-10-21", "2026-10-19") == [False])
        check("after the season, before the new league year", run("2027-06-20") == [False])
        check("the next summer, no schedule yet", run("2027-07-10") == [])
        check("an ordinary trade isn't checked", run("2026-12-01", sat=False) == [])
    finally:
        cal.opening_night = saved


def test_holds():
    print("\n-- § 4.5: a free-agent hold isn't a contract to trade --")
    ctx = {"cur_season": "26-27", "bios": {
        "rfa": {"name": "R", "type": "player", "cap_holds": {"26-27": "RFA"}},
        "ufa": {"name": "U", "type": "player", "cap_holds": {"26-27": "UFA"}},
        "later": {"name": "L", "type": "player", "cap_holds": {"27-28": "UFA"}},
        "option": {"name": "O", "type": "player", "cap_holds": {"26-27": "PLAYER_OPT"}},
        "rights": {"name": "D", "type": "draft-rights", "cap_holds": {"26-27": "UFA"}}}}

    def blocked(slug, **kw):
        return bool(tx._check_traded_holds(
            trade(("ATL", "BOS", [{"type": "player", "slug": slug}]), **kw), ctx))
    check("RFA hold blocked", blocked("rfa"))
    check("UFA hold blocked", blocked("ufa"))
    check("a hold that starts next season is fine", not blocked("later"))
    check("an option year is a contract", not blocked("option"))
    check("draft rights are tradeable", not blocked("rights"))
    check("a sign-and-trade is how he moves",
          not blocked("rfa", is_sign_and_trade=True, sign_and_trade_players=["rfa"]))
    check("but only for the player signed",
          blocked("rfa", is_sign_and_trade=True, sign_and_trade_players=["ufa"]))


def test_rollback():
    print("\n-- a trade that fails halfway is undone --")
    names = ("DATA_DIR", "PICKS_FILE", "TRADING_BLOCK_FILE", "TEAM_STATE_FILE",
             "TRADE_EXCEPTIONS_FILE", "TRANSACTIONS_FILE", "CAP_LEVELS_FILE",
             "load_player_bios", "load_team_state", "load_trade_exceptions", "_run_validation",
             "_describe_pick_claims", "_apply_trade", "_append_transaction", "notify_transaction")
    saved = {n: getattr(tx, n) for n in names}
    saved_out = seed_store.DEFAULT_OUT
    d = TMP / "data"
    d.mkdir()
    tx.DATA_DIR = d
    for n in ("PICKS_FILE", "TRADING_BLOCK_FILE", "TEAM_STATE_FILE", "TRADE_EXCEPTIONS_FILE",
              "TRANSACTIONS_FILE", "CAP_LEVELS_FILE"):
        setattr(tx, n, d / n.lower())
    seed_store.DEFAULT_OUT = d / "tree.json"
    rosters = d / "atl-roster.csv", d / "bos-roster.csv"
    rosters[0].write_text("SLUG\nplayer-a\n")
    rosters[1].write_text("SLUG\n")
    tx.PICKS_FILE.write_text("picks before\n")
    before = {f.name: f.read_text() for f in d.iterdir()}
    reg_before = registry.REGISTRY_FILE.read_text()
    posted = []
    tx.load_player_bios = tx.load_team_state = tx.load_trade_exceptions = lambda: {}
    tx._run_validation = lambda *a: []
    tx._describe_pick_claims = lambda details: None
    tx.notify_transaction = lambda *a, **k: posted.append(a)
    ledger_fails = {"v": False}

    def half(details, date, info, txn_id):
        rosters[0].write_text("SLUG\n")
        rosters[1].write_text("SLUG\nplayer-a\n")
        tx.PICKS_FILE.write_text("picks after\n")
        tx.TEAM_STATE_FILE.write_text("{}")          # didn't exist before
        registry.add_protected((2098, 1, "ATL"), on=ref(2098, 1, "ATL"),
                               bands=[{"min": 1, "max": 5, "to": "ATL"}, {"min": 6, "max": 60, "to": "BOS"}])
        if not ledger_fails["v"]:
            raise OSError("disk full")
        return ["ATL", "BOS"]

    def bad_append(txn):
        raise OSError("disk full")
    tx._apply_trade, tx._append_transaction = half, bad_append
    d_in = trade(("ATL", "BOS", [{"type": "player", "slug": "player-a"}]))
    try:
        for label, late in (("failing partway through", False), ("failing at the ledger", True)):
            ledger_fails["v"] = late
            try:
                tx.apply_trade(d_in, "2026-12-24", {"name": "t"})
                check(f"{label}: the error comes out", False)
            except OSError:
                check(f"{label}: the error comes out", True)
            after = {f.name: f.read_text() for f in d.iterdir()}
            check(f"{label}: every file is as it was", after == before, after)
            check(f"{label}: so is the pick registry", registry.REGISTRY_FILE.read_text() == reg_before)
        check("nothing was announced", posted == [])
        check("the locks are free again", not tx._txn_lock.locked() and not tx._picks_lock.locked())
        tx._append_transaction = lambda txn: None
        tx.apply_trade(d_in, "2026-12-24", {"name": "t"})
        check("a trade that works stays", rosters[1].read_text() == "SLUG\nplayer-a\n" and len(posted) == 1)
        dup = trade(("ATL", "BOS", [{"type": "player", "slug": "player-a"}] * 2))
        try:
            tx.apply_trade(dup, "2026-12-24", {"name": "t"})
            check("the same player twice is refused", False)
        except HTTPException as exc:
            check("the same player twice is refused", exc.status_code == 422)
    finally:
        for n, v in saved.items():
            setattr(tx, n, v)
        seed_store.DEFAULT_OUT = saved_out


def main():
    global TMP
    orig = registry.REGISTRY_FILE
    with tempfile.TemporaryDirectory() as td:
        TMP = Path(td)
        registry.REGISTRY_FILE = TMP / "registry.json"
        registry.save_registry(registry._empty())
        try:
            for fn in (test_protections, test_terms, test_ladders, test_unrecorded,
                       test_deadline, test_sign_and_trade_timing, test_holds, test_rollback):
                fn()
        finally:
            registry.REGISTRY_FILE = orig
    print()
    if FAILS:
        print(f"FAILED: {FAILS}")
        return 1
    print("TRADE TERMS AND ROLLBACK TESTS PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
