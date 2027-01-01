"""Regression tests for the join form's Discord notice and GET /api/join (routers/misc.py).

What must keep being true:

  * the first message pings the Recruiter role, and only the first;
  * nothing an applicant types can ping anyone;
  * the social handle is in the notice;
  * a long application is split within Discord's limit with nothing lost, and
    a huge one is capped rather than flooding the channel;
  * a recruiter reads applications without the IP and browser data, an admin
    reads everything, and nobody else reads anything;
  * a recruiter can set an application's status, which records who did it, and
    nobody else can; an application from before statuses reads as new;
  * the address is the visitor's, from X-Real-IP, never our own; a match with
    one member is flagged and a match with several is not.

    venv/bin/python -m tests.test_join_notice
"""
from __future__ import annotations

from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import auth, misc

SUB = {
    "flags": [], "discord": "newguy", "reddit": "u/newguy",
    "social_platform": "Instagram", "social_handle": "newguy_ig",
    "location": "Boston", "activity_level": "daily", "background": ["2k", "fan"],
    "background_notes": "notes", "teams_interest": "BOS", "team_plan": "win",
    "how_found": "reddit",
}


def test_short_notice():
    [m] = misc._join_messages(SUB)
    assert m["content"].startswith(f"<@&{misc._RECRUITER_ROLE}>")
    assert "Instagram: `newguy_ig`" in m["content"]
    assert m["allowed_mentions"] == {"parse": [], "roles": [misc._RECRUITER_ROLE]}


def test_long_notice_splits_without_loss():
    plan, notes = "p" * 1700, "n" * 1700
    msgs = misc._join_messages({**SUB, "team_plan": plan, "background_notes": notes})
    assert len(msgs) > 1
    assert all(len(m["content"]) <= 2000 for m in msgs)
    joined = "\n".join(m["content"] for m in msgs)
    assert plan in joined and notes in joined and joined.endswith("reddit")


def test_only_first_pings_and_never_everyone():
    msgs = misc._join_messages({**SUB, "team_plan": "@everyone " * 300})
    assert len(msgs) > 1
    assert all(m["allowed_mentions"]["parse"] == [] for m in msgs)
    assert all(m["allowed_mentions"]["roles"] == [] for m in msgs[1:])


def test_huge_notice_is_capped():
    msgs = misc._join_messages({**SUB, "team_plan": "x" * 50_000})
    assert len(msgs) == misc._JOIN_MAX_MESSAGES
    assert "Cut here" in msgs[-1]["content"]


def test_every_message_goes_to_the_shared_queue():
    with mock.patch.object(misc.discord_transport, "send") as send:
        misc._notify_join_discord({**SUB, "team_plan": "p" * 3000})
    assert send.call_count == len(misc._join_messages({**SUB, "team_plan": "p" * 3000}))
    assert all(c.args[0] == misc._DISCORD_JOIN_CHANNEL for c in send.call_args_list)


def _get_join(roles):
    app = FastAPI()
    app.include_router(misc.router)
    if roles is not None:
        app.dependency_overrides[auth.get_token_info] = lambda: {"name": "X", "roles": roles}
    stored = [{**SUB, "id": "1", "submitted_at": "2026-06-25T12:00:00Z", "ip": "1.2.3.4",
               "user_agent": "UA", "referrer": "r", "fingerprint": "f", "time_to_submit_ms": 9}]
    with mock.patch.object(misc, "_load_json", return_value=stored):
        return TestClient(app).get("/api/join")


def test_who_reads_applications():
    [s] = _get_join(["recruiter"]).json()
    assert s["discord"] == "newguy" and s["id"] == "1"
    assert not {"ip", "user_agent", "referrer", "fingerprint"} & set(s)
    assert _get_join(["admin"]).json()[0]["ip"] == "1.2.3.4"
    assert _get_join(["stats", "bod"]).status_code == 403
    assert _get_join(None).status_code == 401



def test_status():
    app = FastAPI()
    app.include_router(misc.router)
    who = {"name": "Rec", "roles": ["recruiter"]}
    app.dependency_overrides[auth.get_token_info] = lambda: who
    store = [{**SUB, "id": "1", "submitted_at": "2026-06-25T12:00:00Z", "ip": "1.2.3.4"}]
    with mock.patch.object(misc, "_load_json", side_effect=lambda *_: [dict(s) for s in store]), \
         mock.patch.object(misc, "_save_json", side_effect=lambda _, d: store.__setitem__(slice(None), d)), \
         mock.patch.object(misc, "log_write"):
        c = TestClient(app)
        assert c.get("/api/join").json()[0]["status"] == "new"
        r = c.put("/api/join/1/status", json={"status": "contacted"})
        assert r.status_code == 200 and r.json()["status_by"] == "Rec" and "ip" not in r.json()
        assert store[0]["status"] == "contacted" and store[0]["ip"] == "1.2.3.4"
        assert c.put("/api/join/1/status", json={"status": "nope"}).status_code == 422
        assert c.put("/api/join/2/status", json={"status": "new"}).status_code == 404
        who["roles"] = ["stats"]
        assert c.put("/api/join/1/status", json={"status": "new"}).status_code == 403


def test_submit_stores_then_notifies():
    app = FastAPI()
    app.include_router(misc.router)
    saved = []
    with mock.patch.object(misc, "_load_json", side_effect=lambda _, default: default), \
         mock.patch.object(misc, "_save_json", side_effect=lambda _, d: saved.append(d)), \
         mock.patch.object(misc, "_notify_join_discord") as notify:
        r = TestClient(app).post("/api/join", json={k: v for k, v in SUB.items() if k != "flags"})
    assert r.status_code == 200, r.text
    assert saved[0][0]["status"] == "new" and saved[0][0]["discord"] == "newguy"
    notify.assert_called_once_with(saved[0][0])



def _submit_flags(seen, headers):
    app = FastAPI()
    app.include_router(misc.router)
    saved = []
    load = lambda f, default: seen if f == misc.MEMBER_SEEN_FILE else default
    body = {**{k: v for k, v in SUB.items() if k != "flags"}, "tz": "T", "screen": "S", "lang": "L"}
    with mock.patch.object(misc, "_load_json", side_effect=load), \
         mock.patch.object(misc, "_save_json", side_effect=lambda _, d: saved.append(d)), \
         mock.patch.object(misc, "_notify_join_discord"):
        assert TestClient(app).post("/api/join", json=body, headers=headers).status_code == 200
    return saved[0][0]["ip"], saved[0][0]["flags"]


def test_matches():
    real = {"x-real-ip": "9.9.9.9", "x-forwarded-for": "6.6.6.6"}
    who = {"ips": ["9.9.9.9"], "timezones": ["T"], "screens": ["S"], "languages": ["L"]}
    assert _submit_flags({"A": who}, real) == ("9.9.9.9", ["ip_match:A", "fingerprint_match:A"])
    assert _submit_flags({"A": who, "B": who}, real) == ("9.9.9.9", [])
    assert _submit_flags({"A": {"ips": ["127.0.0.1"]}}, {}) == (None, [])


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
