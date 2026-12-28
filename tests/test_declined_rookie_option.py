"""§ 3.1: a team that held a first-rounder's rookie-scale deal can't re-sign
him for more than the option on it that was declined, and § 6.2: nor extend
him instead.

    venv/bin/python -m tests.test_declined_rookie_option
"""
import copy
import sys
import tempfile
from pathlib import Path

from tests import _yos
_yos.pin()
from routers import transactions as T
from routers import waivers as W

# pin() keys the ledger cache on this file's stat, so it has to exist.
_tmp = tempfile.TemporaryDirectory()
T.TRANSACTIONS_FILE = Path(_tmp.name) / "transactions.json"
T.TRANSACTIONS_FILE.write_text("[]")

FAILS = []
LIMIT = 5_595_827


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def pin(events):
    st = T.TRANSACTIONS_FILE.stat()
    T._BIRD_LEDGER_CACHE.update({"key": (st.st_mtime, st.st_size), "index": {"p": list(events)}})


REC = {"season": "27-28", "team": "UTA", "date": "2026-11-01", "amount": LIMIT}
EVENTS = [("2024-06-27", "sign", "MIA"), ("2025-06-18", "trade", "MIN"), ("2026-06-20", "trade", "UTA")]


def sign(team, year1, season="27-28", events=EVENTS, rec=REC, kind="player", **bio):
    pin(events)
    d = T.SignDetails(player="p", team=team, contract=T.ContractIn(type=kind, salaries={season: str(year1)}))
    return T._check_declined_rookie_option(d, {"p": {"declined_rookie_option": rec, **bio}}, season)


def main():
    print("who and how much")
    check("the declining team, at the option amount, passes", sign("UTA", LIMIT).passed)
    r = sign("UTA", LIMIT + 1)
    check("...and a dollar over is an error", not r.passed and r.level == "error")
    check("a team that traded him away earlier is bound too", not sign("MIN", LIMIT + 1).passed)
    check("so is the team that signed the rookie deal", not sign("MIA", LIMIT + 1).passed)
    check("any other team is free", sign("BOS", 30_000_000) is None)
    after = [*EVENTS, ("2027-01-10", "trade", "ORL")]
    check("a team he is traded to after the decline is bound", not sign("ORL", LIMIT + 1, events=after).passed)
    check("with no signing on file, the drafting team is bound",
          not sign("MIA", LIMIT + 1, events=EVENTS[1:], draft_team="MIA").passed)
    check("a team that claimed him is bound", not sign("SAC", LIMIT + 1, rec={**REC, "claimed_by": ["SAC"]}).passed)

    print("\nwhen it stops")
    check("another season's signing is left alone", sign("UTA", 30_000_000, season="28-29") is None)
    signed = [*EVENTS, ("2027-07-08", "sign", "BOS")]
    check("he has signed somewhere since", sign("UTA", 30_000_000, events=signed) is None)
    check("no declined option", sign("UTA", 30_000_000, rec=None) is None)
    check("a two-way deal is left alone", sign("UTA", 1, kind="two-way") is None)
    r = sign("UTA", LIMIT, rec={**REC, "amount": None})
    check("amount not on file is a warning", not r.passed and r.level == "warning")

    print("\nrecording it")
    store = {"p": {"name": "P", "draft_year": 2024, "draft_round": 1, "draft_pick": 21,
                   "salaries": {"26-27": "$3,512,760", "27-28": f"${LIMIT:,}", "28-29": "$13,989,567"},
                   "cap_holds": {"27-28": "TEAM_OPT", "28-29": "RFA"}}}
    real = {n: getattr(T, n) for n in ("load_player_bios", "save_player_bios", "_build_team_map",
                                       "_declined_option_hold", "log_write")}
    T.load_player_bios = lambda: copy.deepcopy(store)
    T.save_player_bios = lambda b: (store.clear(), store.update(copy.deepcopy(b)))
    T._build_team_map = lambda: {"p": "BOS"}
    T._declined_option_hold = lambda *a: (6_674_244, None)
    T.log_write = lambda *a, **k: None
    before = copy.deepcopy(store)
    opt = dict(player="p", option_type="TEAM_OPT", year="27-28")
    T._apply_option(T.OptionDetails(decision="decline", **opt), {"name": "t"})
    rec = store["p"].get("declined_rookie_option") or {}
    check("a decline records the option's own salary, not the hold that replaces it",
          rec.get("amount") == LIMIT and rec.get("team") == "BOS" and store["p"]["salaries"]["27-28"] == "$6,674,244")
    store["p"]["cap_holds"]["27-28"] = "TEAM_OPT"
    T._apply_option(T.OptionDetails(decision="accept", **opt), {"name": "t"})
    check("reversing the decline clears it", "declined_rookie_option" not in store["p"])
    store.clear()
    store.update(before)
    store["p"]["draft_round"] = 2
    T._apply_option(T.OptionDetails(decision="decline", **opt), {"name": "t"})
    check("a second-rounder's option records nothing", "declined_rookie_option" not in store["p"])

    print("\nwaivers")
    store["p"] = {"name": "P", "declined_rookie_option": dict(REC)}
    real_w = {n: getattr(W, n) for n in ("load_player_bios", "save_player_bios", "_apply_sign", "_forward_contract", "DATA_DIR")}
    W.load_player_bios, W.save_player_bios = T.load_player_bios, T.save_player_bios
    W._apply_sign = lambda *a, **k: None
    W._forward_contract = lambda *a: {"type": "player", "salaries": {"26-27": "1"}}
    W.DATA_DIR = W.DATA_DIR / "no-such-dir"
    store["p"].pop("declined_rookie_option")
    W._apply_waiver_transfer({"date": "2026-12-22", "details": {"player": "p", "team": "MIA", "_snapshot": {
        "declined_rookie_option": dict(REC)}}}, {"team": "SAC"}, "2026-12-24", {"name": "t"})
    check("a claim gives the record back and adds the claiming team",
          store["p"].get("declined_rookie_option", {}).get("claimed_by") == ["SAC"])
    for n, v in real_w.items():
        setattr(W, n, v)

    print("\nextending him instead (§ 6.2)")
    pin([("2024-06-27", "sign", "BOS")])
    bio = {"name": "P", "draft_year": 2024, "draft_round": 1, "draft_pick": 21,
           "salaries": {"24-25": "$3,000,000", "25-26": "$3,353,040", "26-27": "$3,512,760", "27-28": "$6,674,244"},
           "cap_holds": {"27-28": "UFA"}, "guaranteed": {}, "declined_rookie_option": {**REC, "team": "BOS"}}
    ctx = {"bios": {"p": bio}, "cap_levels": {}, "cur_season": "26-27", "txn_date": "2026-12-25",
           "team_state": {}, "trade_exceptions": {}}
    ext = T.ExtensionDetails(player="p", team="BOS", kind="veteran", contract=T.ContractIn(
        type="player", salaries={"27-28": "$4,900,000", "28-29": "$5,000,000"}))
    ids = {c.check: c for c in T._validate_extension(ext, ctx)}
    check("a declined rookie deal can't be extended",
          "extension_no_rookie_option" in ids and not ids["extension_no_rookie_option"].passed)
    bio.pop("declined_rookie_option")
    check("without the decline the check doesn't appear",
          "extension_no_rookie_option" not in {c.check for c in T._validate_extension(ext, ctx)})
    for n, v in real.items():
        setattr(T, n, v)

    print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'all passed'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
