"""Negotiation threads (routers.negotiation) — one chat per FA offer and per
extension proposal. Spec: nbn-today/docs/negotiation-threads-spec.md.

House style: everything patched into memory, route functions called directly
with an `info` dict. What's pinned, because each is a decision:

  * **Parties only.** The team's front office, the agent holding the player,
    the head, and the assigned committee once advanced. A stranger, an
    unassigned committee member and a rival team get a 404, the same answer as
    a thread that doesn't exist.
  * **The committee reads and posts** once the player is advanced (owner's
    call, 2026-12-21), and not before.
  * **Events come from the record**, not copies: a remand note appears once,
    as the agent's send-back.
  * **Posting closes** when the offer is decided or voided.
  * **Hidden messages** read as hidden to everyone but the head, even once
    published; **publishing** is head-only and only after the decision.
  * **The inbox stacks**: a second message updates the unread notice rather
    than adding another.

    venv/bin/python -m tests.test_negotiation
"""
from __future__ import annotations

import copy
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
import routers.negotiation as neg  # noqa: E402
import routers.free_agency as fa  # noqa: E402
import routers.poext as poext  # noqa: E402
import routers.inbox as inbox  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def raises(name, status, fn):
    try:
        fn()
    except HTTPException as e:
        check(f"{name} → {status}", e.status_code == status)
        return
    check(f"{name} → {status} (no error)", False)


MEMBERS = {
    "head": {"roles": ["fac_head", "poext_head"]},
    "lalGm": {"roles": ["lal"]},
    "lalCoach": {"roles": ["lal"]},
    "bosGm": {"roles": ["bos"]},
    "agentA": {"roles": ["agent"]},
    "voter": {"roles": ["fac", "poext"]},
    "otherVoter": {"roles": ["fac", "poext"]},
}


def who(name):
    return {"name": name, "roles": MEMBERS[name]["roles"]}


HEAD, LAL, LAL2, BOS = who("head"), who("lalGm"), who("lalCoach"), who("bosGm")
AGENT, VOTER, OTHER = who("agentA"), who("voter"), who("otherVoter")

FA_STATE: dict = {}
OFFERS: list = []
BALLOTS: dict = {}
PX_STATE: dict = {}
PROPOSALS: list = []
VOTES: dict = {}

fa._load_state = lambda: FA_STATE
fa._load_offers = lambda: OFFERS
fa._save_offers = lambda o: None
fa._load_ballots = lambda: BALLOTS
fa._player_name = lambda slug: slug
poext._load_state = lambda: PX_STATE
poext._load_proposals = lambda: PROPOSALS
poext._save_proposals = lambda p: None
poext._load_votes = lambda: VOTES
# A trade's thread is covered in test_trade_requests.py.
neg.tr._load_store = lambda: {"seq": 0, "items": []}
poext._player_display_name = lambda slug: slug
neg.load_members = lambda: MEMBERS
neg.log_write = lambda info, msg: None
neg.THREAD_READS_FILE = Path(tempfile.mkdtemp()) / "thread-reads.json"

SENT: list = []
neg.inbox = type("FakeInbox", (), {
    "notify_member": staticmethod(lambda name, text, **kw: SENT.append((name, text, kw))),
    "mark_read_where": staticmethod(lambda match, username=None: 0),
})


def offer(**kw):
    o = {"id": "o1", "number": 1, "player": "fa-guy", "team": "LAL", "round_id": "r1",
         "status": "submitted", "version": 1, "versions": [], "remands": [],
         "archived_at": None, "submitted_by": "lalGm", "created_by": "lalGm",
         "offer": {"contract": {"salaries": {"27-28": "$10,000,000"}, "cap_holds": {}}},
         "history": [{"ts": "2026-12-01T10:00:00+00:00", "actor": "lalGm", "from": None, "to": "draft"},
                     {"ts": "2026-12-01T11:00:00+00:00", "actor": "lalGm", "from": "draft",
                      "to": "submitted", "version": 1}]}
    o.update(kw)
    return o


def reset():
    FA_STATE.clear()
    FA_STATE.update({"seq": 1, "players": {"fa-guy": {"rounds": [], "subcommittee": ["voter"]}}})
    OFFERS[:] = [offer()]
    BALLOTS.clear()
    PX_STATE.clear()
    PX_STATE.update({"seq": 1, "players": {}})
    PROPOSALS[:] = []
    VOTES.clear()
    SENT.clear()
    if neg.THREAD_READS_FILE.exists():
        neg.THREAD_READS_FILE.unlink()


fa._round_id_for = lambda state, slug: "r1"


def claim(advanced=False):
    FA_STATE["players"]["fa-guy"]["agent"] = {
        "round_id": "r1", "claimed_by": "agentA", "claimed_at": "2026-12-02T09:00:00+00:00",
        "released_at": None, "advanced_at": "2026-12-03T09:00:00+00:00" if advanced else None,
        "advanced_by": "agentA" if advanced else None, "returns": []}


def post(info, text="hi", kind="offer", rid="o1"):
    return neg.post_message(kind, rid, neg.MessageIn(text=text), info)


# ── who's a party ─────────────────────────────────────────────────────────────

print("parties")
reset()
check("team member reads", neg.get_thread("offer", "o1", LAL)["my_role"] == "team")
check("head reads", neg.get_thread("offer", "o1", HEAD)["my_role"] == "head")
raises("rival team", 404, lambda: neg.get_thread("offer", "o1", BOS))
raises("unclaimed agent", 404, lambda: neg.get_thread("offer", "o1", AGENT))
raises("signed out", 404, lambda: neg.get_thread("offer", "o1", None))
raises("committee before advance", 404, lambda: neg.get_thread("offer", "o1", VOTER))
claim()
check("claiming agent reads", neg.get_thread("offer", "o1", AGENT)["my_role"] == "agent")
raises("committee while with agent", 404, lambda: post(VOTER))
claim(advanced=True)
check("assigned voter reads once advanced", neg.get_thread("offer", "o1", VOTER)["my_role"] == "committee")
check("assigned voter can post", post(VOTER, "why back-loaded?")["by"] == "voter")
raises("unassigned voter", 404, lambda: neg.get_thread("offer", "o1", OTHER))
OFFERS[0]["status"] = "draft"
raises("nobody but the team sees a draft", 404, lambda: neg.get_thread("offer", "o1", AGENT))

# ── the timeline ──────────────────────────────────────────────────────────────

print("timeline")
reset()
claim()
o = OFFERS[0]
o["remands"].append({"at": "2026-12-02T10:00:00+00:00", "by": "agentA",
                     "note": "Needs $2M more in year 1", "from_version": 1})
o["versions"].append({"version": 1, "offer": copy.deepcopy(o["offer"])})
o["history"].append({"ts": "2026-12-02T10:00:00+00:00", "actor": "agentA",
                     "from": "submitted", "to": "returned"})
o["offer"]["contract"]["salaries"]["27-28"] = "$12,000,000"
o["version"] = 2
o["history"].append({"ts": "2026-12-02T12:00:00+00:00", "actor": "lalGm",
                     "from": "returned", "to": "submitted", "version": 2})
post(LAL, "Done, see v2")
items = neg.get_thread("offer", "o1", LAL)["items"]
types = [i["type"] for i in items]
check("order: submit, claim, remand, resubmit, message",
      types == ["submitted", "claimed", "remand", "resubmitted", "message"])
check("remand note appears once", sum(1 for i in items if "Needs $2M" in (i.get("text") or "")) == 1)
check("v1 terms on the submit", items[0]["terms"]["salaries"]["27-28"] == "$10,000,000")
check("v2 terms on the resubmit", items[3]["terms"]["salaries"]["27-28"] == "$12,000,000")

# ── open and closed ───────────────────────────────────────────────────────────

print("open / closed")
reset()
check("submitted is open", neg.get_thread("offer", "o1", LAL)["can_post"])
OFFERS[0]["status"] = "voided"
raises("voided takes no messages", 409, lambda: post(LAL))
OFFERS[0]["status"] = "submitted"
OFFERS[0]["archived_at"] = "2026-12-05T00:00:00+00:00"
raises("decided takes no messages", 409, lambda: post(LAL))
raises("blank message", 422, lambda: post(LAL, "   "))
BALLOTS["fa-guy"] = {"r1": {"final": {"locked_at": "2026-12-05T00:00:00+00:00", "locked_by": "head",
                                      "path": "committee",
                                      "winner": {"key": "o1", "declared_at": "2026-12-05T01:00:00+00:00",
                                                 "declared_by": "head"}}}}
texts = [i["text"] for i in neg.get_thread("offer", "o1", LAL)["items"]]
check("result shows", "Result: this offer won" in texts)

# ── notices ───────────────────────────────────────────────────────────────────

print("notices")
reset()
post(LAL, "anyone there?")
to = {n for n, _, _ in SENT}
check("unclaimed: head and the rest of the team hear it", to == {"head", "lalCoach"})
SENT.clear()
claim()
post(AGENT, "looking at it")
to = {n for n, _, _ in SENT}
check("claimed: team hears, head doesn't", to == {"lalGm", "lalCoach"})
check("notice links to the thread", SENT[0][2]["link"] == "/free-agency?thread=offer:o1")
check("notice stacks by ref", SENT[0][2]["ref"] == "thread:offer:o1" and SENT[0][2]["stack"](3).startswith("3 new"))

# ── unread ────────────────────────────────────────────────────────────────────

print("unread")
reset()
claim()
post(AGENT, "one")
post(AGENT, "two")
mine = neg.my_threads(LAL)
check("team sees 2 unread + the claim", mine[0]["unread"] == 3)
neg.mark_read("offer", "o1", LAL)
check("read clears it", neg.my_threads(LAL)[0]["unread"] == 0)
check("own messages never unread", neg.my_threads(AGENT)[0]["unread"] == 0)
check("rival team's list is empty", neg.my_threads(BOS) == [])

# ── hide and publish ──────────────────────────────────────────────────────────

print("hide / publish")
reset()
m = post(LAL, "something rude")
raises("team can't hide", 403, lambda: neg.hide_message("offer", "o1", m["id"], True, LAL))
neg.hide_message("offer", "o1", m["id"], True, HEAD)
msg = [i for i in neg.get_thread("offer", "o1", LAL)["items"] if i["type"] == "message"][0]
check("hidden to the team", msg["hidden"] and msg["text"] is None)
msg = [i for i in neg.get_thread("offer", "o1", HEAD)["items"] if i["type"] == "message"][0]
check("head still reads it", msg["text"] == "something rude")
raises("can't publish a live one", 409, lambda: neg.publish_thread("offer", "o1", True, HEAD))
OFFERS[0]["archived_at"] = "2026-12-05T00:00:00+00:00"
raises("team can't publish", 403, lambda: neg.publish_thread("offer", "o1", True, LAL))
neg.publish_thread("offer", "o1", True, HEAD)
pub = neg.get_thread("offer", "o1", None)
check("published: public can read", pub["id"] == "o1" and not pub["can_post"])
check("published: hidden stays hidden", all(i["text"] is None for i in pub["items"] if i.get("hidden")))
check("published list has it", [t["id"] for t in neg.published_threads()] == ["o1"])
neg.publish_thread("offer", "o1", False, HEAD)
raises("unpublished again", 404, lambda: neg.get_thread("offer", "o1", None))

reset()
OFFERS[0]["status"] = "voided"
OFFERS.append(offer(id="o2", number=2, team="BOS"))
raises("a voided bid stays private while a rival's is live", 409,
       lambda: neg.publish_thread("offer", "o1", True, HEAD))
OFFERS[1]["status"] = "voided"
neg.publish_thread("offer", "o1", True, HEAD)
check("with no bid left it can go public", neg.get_thread("offer", "o1", None)["id"] == "o1")
OFFERS[1]["status"] = "submitted"
raises("a new live bid makes it private again", 404, lambda: neg.get_thread("offer", "o1", None))
check("...and off the public list", neg.published_threads() == [])

# ── extensions ────────────────────────────────────────────────────────────────

print("extensions")
reset()
PROPOSALS.append({"id": "p1", "number": 1, "player": "ext-guy", "team": "LAL",
                  "status": "submitted", "version": 1, "versions": [], "remands": [],
                  "archived_at": None, "contract": {"salaries": {"27-28": "$5,000,000"}, "cap_holds": {}},
                  "history": [{"ts": "2026-12-01T11:00:00+00:00", "actor": "lalGm", "from": "draft",
                               "to": "submitted", "version": 1}]})
PX_STATE["players"]["ext-guy"] = {"subcommittee": ["voter"], "agent": {
    "cycle": "p1", "claimed_by": "agentA", "claimed_at": "2026-12-02T00:00:00Z",
    "released_at": None, "advanced_at": None, "returns": []}}
check("agent reads", neg.get_thread("extension", "p1", AGENT)["my_role"] == "agent")
raises("voter before advance", 404, lambda: neg.get_thread("extension", "p1", VOTER))
PX_STATE["players"]["ext-guy"]["agent"]["advanced_at"] = "2026-12-03T00:00:00Z"
check("voter after advance", post(VOTER, "q", kind="extension", rid="p1")["role"] == "committee")
PROPOSALS[0].update(status="agreed", archived_at="2026-12-04T00:00:00Z")
VOTES["ext-guy"] = {"p1": {"votes": {}, "final": {"locked_at": "2026-12-04T00:00:00Z",
                                                  "locked_by": "head", "outcome": "agreed",
                                                  "path": "automatic"}}}
t = neg.get_thread("extension", "p1", LAL)
check("extension result", any(i["type"] == "result" and "agreed" in i["text"] for i in t["items"]))
check("closed after the vote", not t["can_post"])
check("notice links to /extensions", any(kw["link"] == "/extensions?thread=extension:p1" for _, _, kw in SENT))

# ── inbox stacking ────────────────────────────────────────────────────────────

print("inbox stack")
STORE: dict = {}
inbox._load_store = lambda: STORE
inbox._save_store = lambda s: None
inbox.muted_kinds = lambda u: set()
stack = lambda n: f"{n} new messages"  # noqa: E731
inbox.notify_member("x", "a wrote", link="/free-agency", ref="thread:offer:o1", stack=stack)
inbox.notify_member("x", "b wrote", link="/free-agency", ref="thread:offer:o1", stack=stack)
check("two messages, one notice", len(STORE["x"]) == 1 and STORE["x"][0]["text"] == "2 new messages")
inbox.mark_read_where(lambda it: it.get("ref") == "thread:offer:o1", username="y")
check("marking another member's inbox leaves x unread", not STORE["x"][0]["read"])
inbox.mark_read_where(lambda it: it.get("ref") == "thread:offer:o1", username="x")
inbox.notify_member("x", "c wrote", link="/free-agency", ref="thread:offer:o1", stack=stack)
check("after reading, a fresh notice starts", len(STORE["x"]) == 2 and STORE["x"][-1]["text"] == "c wrote")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
