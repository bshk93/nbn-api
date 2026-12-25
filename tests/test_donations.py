"""`routers/donations.py` — the league funding tracker.

Read is public (the site's /donations/ page has no auth gate), writes are
`bod`-only. Pins:

  * add and edit both validate team/member/amount/date the same way
  * an edit stamps `updated_by`/`updated_at` without touching `added_by`/`added_at`
  * a plain member (no `bod`) can read but not write
  * editing a nonexistent id is a 404, not a silent no-op

Writes go to a temp directory; nothing here touches donations.json, the NB¥
ledger or the balances in NBS_DATA_DIR.

    venv/bin/python -m tests.test_donations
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
import routers.donations as donations  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


BOD_TOKEN   = "b" * 64
PLAIN_TOKEN = "n" * 64
MEMBERS = {
    "Boss":   {"token": BOD_TOKEN,   "roles": ["bod"], "tenures": []},
    "Nobody": {"token": PLAIN_TOKEN, "roles": [],      "tenures": []},
}
auth.load_members = lambda: MEMBERS
# donations.py imports load_members by name, so it needs its own patch. It
# returns no members, so a donation in this test credits nobody.
donations.load_members = lambda: {}

TMP = Path(tempfile.mkdtemp(prefix="nbn-donations-test-"))
donations.DONATIONS_FILE = TMP / "donations.json"
# Belt and braces: if a donation ever does credit someone, it lands here and
# not in the live ledger. This test once gave KVL 15,000 real NB¥ that way.
donations.wallet.LEDGER_FILE = TMP / "nbyen-ledger.jsonl"
donations.wallet.BALANCES_FILE = TMP / "member-balances.json"
donations.log_write = lambda info, msg: None

app = FastAPI()
app.include_router(donations.router)
c = TestClient(app)

BOD   = {"Authorization": "Bearer " + BOD_TOKEN}
PLAIN = {"Authorization": "Bearer " + PLAIN_TOKEN}

VALID = {"team": "LAL", "member": "RJ", "amount": 100, "date": "2026-09-07"}

# ── reading ───────────────────────────────────────────────────────────────────

print("reading")
check("starts empty", c.get("/api/donations").json() == [])
check("no auth required to read", c.get("/api/donations").status_code == 200)

# ── adding ────────────────────────────────────────────────────────────────────

print("adding")
check("plain member can't add", c.post("/api/donations", json=VALID, headers=PLAIN).status_code == 403)
check("no token can't add", c.post("/api/donations", json=VALID).status_code == 401)

r = c.post("/api/donations", json=VALID, headers=BOD)
check("bod can add", r.status_code == 201)
added = r.json()
check("gets an id", bool(added.get("id")))
check("carries the fields", (added["team"], added["member"], added["amount"], added["date"])
      == ("LAL", "RJ", 100, "2026-09-07"))
check("stamps who added it", added["added_by"] == "Boss")
check("shows up on read", c.get("/api/donations").json() == [added])

check("unknown team rejected", c.post("/api/donations",
      json={**VALID, "team": "XXX"}, headers=BOD).status_code == 422)
check("blank member rejected", c.post("/api/donations",
      json={**VALID, "member": "  "}, headers=BOD).status_code == 422)
check("non-positive amount rejected", c.post("/api/donations",
      json={**VALID, "amount": 0}, headers=BOD).status_code == 422)
check("malformed date rejected", c.post("/api/donations",
      json={**VALID, "date": "9/7/2026"}, headers=BOD).status_code == 422)

# ── editing ───────────────────────────────────────────────────────────────────

print("editing")
donation_id = added["id"]
edit_body = {"team": "ATL", "member": "KVL", "amount": 50, "date": "2026-09-08"}

check("plain member can't edit",
      c.put(f"/api/donations/{donation_id}", json=edit_body, headers=PLAIN).status_code == 403)

r = c.put(f"/api/donations/{donation_id}", json=edit_body, headers=BOD)
check("bod can edit", r.status_code == 200)
edited = r.json()
check("fields updated", (edited["team"], edited["member"], edited["amount"], edited["date"])
      == ("ATL", "KVL", 50, "2026-09-08"))
check("id unchanged", edited["id"] == donation_id)
check("original added_by/added_at survive the edit",
      edited["added_by"] == "Boss" and edited["added_at"] == added["added_at"])
check("stamps who edited it", edited["updated_by"] == "Boss")

check("editing a nonexistent id is a 404",
      c.put("/api/donations/nope", json=edit_body, headers=BOD).status_code == 404)

# ── the file on disk ────────────────────────────────────────────────────────

print("the file on disk")
raw = json.loads(donations.DONATIONS_FILE.read_text())
check("exactly one row", len(raw) == 1)
check("the edit persisted", raw[0]["team"] == "ATL" and raw[0]["amount"] == 50)

# ── the NB¥ an edit moves ───────────────────────────────────────────────────

print("the NB¥ an edit moves")
RATE = donations.wallet.NBY_PER_DOLLAR
bal = lambda m: donations.wallet.balances().get(m, 0)
body = {"team": "LAL", "member": "Late", "amount": 10, "date": "2026-09-07"}

late = c.post("/api/donations", json=body, headers=BOD).json()["id"]
check("a donor who isn't a member is credited nothing", bal("Late") == 0)
donations.load_members = lambda: {"Late": {}, "Other": {}}
c.put(f"/api/donations/{late}", json={**body, "date": "2026-09-08"}, headers=BOD)
check("once they join, any edit credits the donation in full", bal("Late") == 10 * RATE)
c.put(f"/api/donations/{late}", json={**body, "amount": 4}, headers=BOD)
check("lowering the amount takes back the difference", bal("Late") == 4 * RATE)
c.put(f"/api/donations/{late}", json={**body, "member": "Other"}, headers=BOD)
check("moving it to another member moves the NB¥",
      (bal("Late"), bal("Other")) == (0, 10 * RATE))
donations.load_members = lambda: {}
c.put(f"/api/donations/{late}", json={**body, "member": "Someone"}, headers=BOD)
check("a donor who has since left still gives back what they were paid", bal("Other") == 0)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: " + ", ".join(FAILS))
    sys.exit(1)
print("all checks passed")
