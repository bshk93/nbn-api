"""The NFL site's narrow power to make nbn.today accounts (routers/nfl_accounts.py).

What it must never be able to do matters more than what it does, so most of
this pins the limits: no roles or tenures on what it creates, no touching an
existing member, no reset of an account an NBN admin has since given roles,
off when the secret is unset, and no way in without it.

Members are an in-memory dict and the wallet is stubbed; nothing touches the
live data dir.

    venv/bin/python -m tests.test_nfl_accounts
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.nfl_accounts as nfl  # noqa: E402
import routers.wallet as wallet  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


MEMBERS = {"bryn": {"token": "t-bryn", "roles": ["admin"], "tenures": []},
           "Rodney McDoom": {"token": "t-rod", "roles": ["okc"], "tenures": []}}
nfl.load_members = lambda: MEMBERS
nfl.save_members = lambda m: None
nfl.log_write = lambda info, msg: None
DROPPED = []
nfl._drop_sessions_for = lambda name: DROPPED.append(name) or 1
CREDITS = []
wallet.has_ref = lambda ref: False
wallet.credit = lambda member, amount, kind, reason, ref=None, via=None: CREDITS.append((member, amount, kind, via)) or amount

app = FastAPI()
app.include_router(nfl.router)
c = TestClient(app)
SECRET = "s" * 40
H = {"X-NBNFL-Service": SECRET}


def create(name, headers=H, by="Rodney McDoom"):
    return c.post("/api/nfl-accounts", json={"name": name, "by": by}, headers=headers)


print("\n-- off and locked --")
os.environ.pop("NBNFL_SERVICE_TOKEN", None)
check("unset secret → 503, even with a header", create("New Guy").status_code == 503)
os.environ["NBNFL_SERVICE_TOKEN"] = SECRET
check("no header → 401", create("New Guy", headers={}).status_code == 401)
check("wrong secret → 401", create("New Guy", headers={"X-NBNFL-Service": "nope"}).status_code == 401)
check("nothing was created", "New Guy" not in MEMBERS)

print("\n-- creating --")
r = create("  New   Guy ")
check("create → 200 with a token", r.status_code == 200 and r.json()["name"] == "New Guy" and len(r.json()["token"]) == 64)
m = MEMBERS.get("New Guy", {})
check("no roles, no tenures", m.get("roles") == [] and m.get("tenures") == [])
check("marked as made by the NFL site, and by whom", m.get("created_via") == "nbnfl" and m.get("created_by") == "Rodney McDoom")
check("the same NB¥ start grant as any member, marked as made on the NFL site",
      CREDITS == [("New Guy", wallet.START_GRANT, "start", "nbnfl")])
r = create("rodney mcdoom")
check("an existing member, any case → 409 naming them", r.status_code == 409 and "Rodney McDoom" in r.json()["detail"])
check("…and they're untouched", MEMBERS["Rodney McDoom"]["token"] == "t-rod")
check("a name with odd characters → 422", create("<script>").status_code == 422)
check("a one-letter name → 422", create("x").status_code == 422)
r = c.post("/api/nfl-accounts", json={"name": "Sneaky", "by": "x", "roles": ["admin"]}, headers=H)
check("roles in the body are ignored", r.status_code == 200 and MEMBERS["Sneaky"]["roles"] == [])

print("\n-- resetting a token --")
old = MEMBERS["New Guy"]["token"]
r = c.post("/api/nfl-accounts/New Guy/reset-token", json={"by": "Rodney McDoom"}, headers=H)
check("reset one it made → new token", r.status_code == 200 and r.json()["token"] != old and MEMBERS["New Guy"]["token"] == r.json()["token"])
check("…and their sessions are dropped", DROPPED == ["New Guy"])
r = c.post("/api/nfl-accounts/Rodney McDoom/reset-token", json={"by": "x"}, headers=H)
check("reset an NBN member's token → 403", r.status_code == 403 and MEMBERS["Rodney McDoom"]["token"] == "t-rod")
MEMBERS["New Guy"]["roles"] = ["lal"]
r = c.post("/api/nfl-accounts/New Guy/reset-token", json={"by": "x"}, headers=H)
check("one it made but an admin since gave roles → 403", r.status_code == 403)
check("reset an unknown name → 404", c.post("/api/nfl-accounts/Nobody/reset-token", json={"by": "x"}, headers=H).status_code == 404)
check("reset without the secret → 401", c.post("/api/nfl-accounts/Sneaky/reset-token", json={"by": "x"}).status_code == 401)

print("\n-- daily limit --")
for i in range(nfl.DAILY_LIMIT):
    create(f"Bulk {i}")
check(f"past {nfl.DAILY_LIMIT} a day → 429", create("One Too Many").status_code == 429)

print("\n" + ("=" * 40))
if FAILS:
    print(f"FAILED: {FAILS}")
    sys.exit(1)
print("test_nfl_accounts: ALL PASS")
