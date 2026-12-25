"""Negotiation threads: one chat per FA offer and per extension proposal —
see nbn-today/docs/negotiation-threads-spec.md.

A thread is the offer's own story told in order: the events its record already
holds (submitted, sent back with the agent's note, resubmitted with new terms,
voided, the vote, the result) with the parties' messages in between. Events are
read off the record every time, never copied, so the thread can't disagree with
the offer. Only the messages are new data, and they live on the record too
(`messages`), so they share its lock, its file and its archive.

Three rules hold the design together:

* **A message never changes terms.** A counter is a remand; agreed terms are a
  resubmit or the head's amend. The chat is the context around the versions.
* **The parties are the people the offer already involves**: the team's front
  office, the agent holding the player, the head (and admin), and once the
  player is advanced, the assigned sub-committee. All of them read and post
  (owner's call, 2026-12-21: voters may ask the team questions). Nobody else
  learns a thread exists, unless the head publishes it after the decision.
* **No Discord.** Negotiation is private; the inbox is the only notice.

Every path is under `/api/fa/` for one reason: the session cookie is honoured
there (`auth._cookie_accepted`), so a member signed in anywhere on the site can
read and post from `/free-agency` without a stored token. Posting a chat line
has no blast radius beyond the line itself, which is the bar that list keeps.
"""
from __future__ import annotations

import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request
from pydantic import BaseModel

from . import fo_hooks
from . import free_agency as fa
from . import inbox
from . import poext
from .auth import get_token_info, has_role, load_members
from .constants import THREAD_READS_FILE
from .storage import _load_json, _save_json, log_write

router = APIRouter()

KINDS = ("offer", "extension")
MAX_TEXT = 2000
# A closed thread stays on the Negotiations list this long, so a team sees how
# it ended; after that it is only reachable from its offer.
CLOSED_LIST_DAYS = 30


# ── the two adapters ──────────────────────────────────────────────────────────
#
# Everything kind-specific is here: where a record lives, who is a party to it,
# whether it still takes messages, and what its player-level events are. The
# thread logic below never branches on kind again.

class _Kind:
    """`ctx` is what one request loads once and passes around: the records,
    the pipeline's state, and its ballots or votes. fa-offers.json alone is
    about 1 MB, so nothing below may load a file per record."""
    name: str
    head_role: str
    committee_role: str
    link: str
    lock = None

    def records(self) -> list[dict]: ...
    def save(self, records: list[dict]): ...
    def ctx(self) -> dict: ...
    def agent(self, rec: dict, ctx: dict) -> Optional[str]: ...
    def committee(self, rec: dict, ctx: dict) -> list[str]: ...
    def player_events(self, rec: dict, ctx: dict) -> list[dict]: ...
    def title(self, rec: dict) -> str: ...
    def terms(self, version: dict) -> dict: ...
    def is_head(self, info: dict) -> bool: ...

    def role(self, info: dict, rec: dict, ctx: dict) -> Optional[str]:
        return _role_by(info, rec, is_head=self.is_head(info), agent=self.agent(rec, ctx),
                        committee_role=self.committee_role, committee=self.committee(rec, ctx))


def _role_by(info: dict, rec: dict, *, is_head: bool, agent: Optional[str],
             committee_role: str, committee: list[str]) -> Optional[str]:
    """The reader's part in this thread, or None for a stranger. Shared by both
    kinds: the only difference between them is where agent and committee come
    from."""
    name = info.get("name")
    if is_head:
        return "head"
    if has_role(info, rec["team"].lower()):
        return "team"
    if rec["status"] == "draft":
        # A draft is the team's scratch pad. Nobody else sees it, so it has no
        # thread for anyone else either.
        return None
    if agent and agent == name:
        return "agent"
    if has_role(info, committee_role) and name in committee:
        return "committee"
    return None


class _Offers(_Kind):
    name = "offer"
    head_role = "fac_head"
    committee_role = "fac"
    link = "/free-agency"

    @property
    def lock(self):
        return fa._fa_lock

    def records(self):
        return fa._load_offers()

    def save(self, records):
        fa._save_offers(records)

    def ctx(self):
        return {"records": fa._load_offers(),
                "state": fa._load_state(), "decisions": fa._load_ballots()}

    def is_head(self, info):
        return fa._is_head(info)

    def _agent_node(self, rec: dict, state: dict) -> dict:
        node = fa._player_entry(state, rec["player"]).get("agent") or {}
        return node if rec.get("round_id") and node.get("round_id") == rec["round_id"] else {}

    def agent(self, rec, ctx):
        node = self._agent_node(rec, ctx["state"])
        return None if node.get("released_at") else node.get("claimed_by")

    def committee(self, rec, ctx):
        state = ctx["state"]
        node = self._agent_node(rec, state)
        # Assigned voters join once the slate reaches them, and keep the thread
        # after the decision. A player sent back to the agent takes it away
        # again until he is re-advanced: the negotiation is the agent's then.
        if not (node.get("advanced_at") or rec.get("archived_at")):
            return []
        return list(fa._player_entry(state, rec["player"]).get("subcommittee") or [])

    def title(self, rec):
        return f"{rec['team']} offer for {fa._player_name(rec['player'])}"

    def terms(self, version):
        c = (version.get("offer") or {}).get("contract") or {}
        return {"salaries": c.get("salaries") or {}, "cap_holds": c.get("cap_holds") or {}}

    def current_terms(self, rec):
        return self.terms(rec)

    def player_events(self, rec, ctx):
        out = _agent_events(self._agent_node(rec, ctx["state"]))
        node = ((ctx["decisions"].get(rec["player"]) or {}).get(rec.get("round_id") or "") or {})
        for u in node.get("unlocks") or []:
            out.append({"type": "unlocked", "at": u["at"], "by": u["by"],
                        "text": "Decision reopened"})
        final = node.get("final")
        if final:
            out.append({"type": "closed", "at": final["locked_at"], "by": final.get("locked_by"),
                        "text": "Voting closed" if final.get("path") == "committee"
                                else "Closed by the agent: no committee vote needed"})
            win = final.get("winner")
            if win:
                out.append({"type": "result", "at": win["declared_at"], "by": win.get("declared_by"),
                            "text": self._result_text(rec, win["key"], ctx)})
        return out

    def _result_text(self, rec, key, ctx):
        if key == rec["id"]:
            return "Result: this offer won"
        if key == fa.QO:
            return "Result: he stays on his qualifying offer"
        if key == fa.NO_SIGNING:
            return "Result: no signing"
        winner = next((o for o in ctx["records"] if o["id"] == key), None)
        return f"Result: {winner['team']}'s offer won" if winner else "Result: another offer won"


class _Proposals(_Kind):
    name = "extension"
    head_role = "poext_head"
    committee_role = "poext"
    link = "/extensions"

    @property
    def lock(self):
        return poext._poext_lock

    def records(self):
        return poext._load_proposals()

    def save(self, records):
        poext._save_proposals(records)

    def ctx(self):
        return {"records": poext._load_proposals(),
                "state": poext._load_state(), "decisions": poext._load_votes()}

    def is_head(self, info):
        return poext._is_head(info)

    def agent(self, rec, ctx):
        return poext._claim_holder(ctx["state"], rec["player"], rec["id"])

    def committee(self, rec, ctx):
        state = ctx["state"]
        if not (poext._is_advanced(state, rec["player"], rec["id"]) or rec.get("archived_at")):
            return []
        return list(poext._player_entry(state, rec["player"]).get("subcommittee") or [])

    def title(self, rec):
        return f"{rec['team']} extension for {poext._player_display_name(rec['player'])}"

    def terms(self, version):
        c = version.get("contract") or {}
        return {"salaries": c.get("salaries") or {}, "cap_holds": c.get("cap_holds") or {}}

    def current_terms(self, rec):
        return self.terms(rec)

    def player_events(self, rec, ctx):
        out = _agent_events(poext._agent_node(ctx["state"], rec["player"], rec["id"]))
        node = poext._vote_node(ctx["decisions"], rec["player"], rec["id"])
        for u in node.get("unlocks") or []:
            out.append({"type": "unlocked", "at": u["at"], "by": u["by"],
                        "text": "Decision reopened"})
        final = node.get("final")
        if final:
            how = ("over 85% of the committee's vote" if final.get("path") == "automatic"
                   else "the lottery draw")
            word = "agreed" if final.get("outcome") == "agreed" else "rejected"
            out.append({"type": "result", "at": final["locked_at"], "by": final.get("locked_by"),
                        "text": f"Result: extension {word}, by {how}"})
        return out


OFFERS = _Offers()
PROPOSALS = _Proposals()
_ADAPTERS: dict[str, _Kind] = {"offer": OFFERS, "extension": PROPOSALS}


def _adapter(kind: str) -> _Kind:
    if kind not in _ADAPTERS:
        raise HTTPException(404, f"Unknown thread kind '{kind}'")
    return _ADAPTERS[kind]


def _agent_events(node: dict) -> list[dict]:
    """Claim, release, advance and send-back, from the agent node both kinds
    keep. The advance note and the send-back reason are left out on purpose:
    each is addressed to the committee or the agent, not to the team."""
    out = []
    if node.get("claimed_at"):
        out.append({"type": "claimed", "at": node["claimed_at"], "by": node.get("claimed_by"),
                    "text": "Took this on as the agent"})
    if node.get("released_at"):
        out.append({"type": "released", "at": node["released_at"], "by": node.get("released_by"),
                    "text": "Agent stepped away"})
    for r in node.get("returns") or []:
        if r.get("advanced_at"):
            out.append({"type": "advanced", "at": r["advanced_at"], "by": r.get("advanced_by"),
                        "text": "Advanced to the committee"})
        out.append({"type": "returned_to_agent", "at": r["at"], "by": r.get("by"),
                    "text": "Sent back to the agent"})
    if node.get("advanced_at"):
        out.append({"type": "advanced", "at": node["advanced_at"], "by": node.get("advanced_by"),
                    "text": "Advanced to the committee"})
    return out


# ── the timeline ──────────────────────────────────────────────────────────────

def _versions(ad: _Kind, rec: dict) -> dict[int, dict]:
    """Terms by version number: the frozen past versions plus the live one."""
    out = {v["version"]: ad.terms(v) for v in rec.get("versions") or []}
    out[rec["version"]] = ad.current_terms(rec)
    return out


def _record_events(ad: _Kind, rec: dict) -> list[dict]:
    terms = _versions(ad, rec)
    out = []
    for h in rec.get("history") or []:
        to, frm = h.get("to"), h.get("from")
        if to == "submitted" and not h.get("amended") and frm in ("draft", "returned"):
            v = h.get("version") or 1
            out.append({"type": "submitted" if frm == "draft" else "resubmitted",
                        "at": h["ts"], "by": h.get("actor"), "version": v,
                        "terms": terms.get(v),
                        "text": "Submitted the offer" if frm == "draft" and ad.name == "offer"
                        else "Submitted the proposal" if frm == "draft"
                        else f"Resubmitted as version {v}"})
        elif to == "voided":
            out.append({"type": "voided", "at": h["ts"], "by": h.get("actor"),
                        "text": f"Voided: {h.get('reason') or ''}".strip()})
        elif frm == "voided":
            out.append({"type": "restored", "at": h["ts"], "by": h.get("actor"),
                        "text": "Restored"})
    for r in rec.get("remands") or []:
        # The remand note is the agent's counter, so it reads as their message,
        # set apart as a send-back. It is not stored twice.
        out.append({"type": "remand", "at": r["at"], "by": r["by"], "text": r["note"],
                    "version": r.get("from_version")})
    for a in rec.get("amendments") or []:
        out.append({"type": "amended", "at": a["at"], "by": a["by"],
                    "version": a.get("to_version"), "terms": terms.get(a.get("to_version")),
                    "text": f"Entered the agreed terms as version {a.get('to_version')}: {a['note']}"})
    return out


def _message_item(m: dict, show_hidden: bool) -> dict:
    item = {"type": "message", "id": m["id"], "at": m["at"], "by": m["by"],
            "role": m.get("role"), "text": m["text"]}
    if m.get("hidden"):
        item["hidden"] = True
        if not show_hidden:
            item["text"] = None
    return item


def _timeline(ad: _Kind, rec: dict, ctx: dict, show_hidden: bool) -> list[dict]:
    items = _record_events(ad, rec) + ad.player_events(rec, ctx)
    items += [_message_item(m, show_hidden) for m in rec.get("messages") or []]
    return sorted(items, key=lambda i: i["at"] or "")


def _is_open(rec: dict) -> bool:
    """Messages are taken while the offer is in play: submitted or sent back,
    not yet decided. A voided offer can be restored, and then it opens again."""
    return rec.get("archived_at") is None and rec["status"] in ("submitted", "returned")


def _still_contested(rec: dict, ctx: dict) -> bool:
    """A voided bid whose player hasn't been decided while another bid on them
    is still in play. Its terms would tell that team what it is up against."""
    return rec.get("archived_at") is None and any(
        r["player"] == rec["player"] and r["id"] != rec["id"] and _is_open(r)
        for r in ctx["records"])


def _is_public(rec: dict, ctx: dict) -> bool:
    return bool(rec.get("published")) and not _is_open(rec) and not _still_contested(rec, ctx)


# ── read marks ────────────────────────────────────────────────────────────────

def _key(kind: str, rec_id: str) -> str:
    return f"{kind}:{rec_id}"


_reads_lock = threading.Lock()


def _load_reads() -> dict:
    return _load_json(THREAD_READS_FILE, {})


def _mark_read(name: str, kind: str, rec_id: str, at: str):
    with _reads_lock:
        reads = _load_reads()
        reads.setdefault(name, {})[_key(kind, rec_id)] = at
        _save_json(THREAD_READS_FILE, reads)


def _unread(items: list[dict], name: str, last_read: Optional[str]) -> int:
    return sum(1 for i in items
               if i.get("by") != name and (last_read is None or (i["at"] or "") > last_read))


# ── lookups and gates ─────────────────────────────────────────────────────────

def _optional_info(request: Request, authorization: Optional[str] = Header(None),
                   nbn_session: Optional[str] = Cookie(None)) -> Optional[dict]:
    try:
        return get_token_info(request, authorization, nbn_session)
    except HTTPException:
        return None


def _find(ad: _Kind, rec_id: str) -> tuple[dict, int, dict]:
    """(ctx, index, record). The ctx carries the records it was found in, so a
    write saves the same list it read."""
    ctx = ad.ctx()
    records = ctx["records"]
    idx = next((i for i, r in enumerate(records) if r["id"] == rec_id), None)
    if idx is None:
        raise HTTPException(404, "Thread not found")
    return ctx, idx, records[idx]


def _is_kind_head(ad: _Kind, info: dict) -> bool:
    return has_role(info, ad.head_role) or has_role(info, "admin")


def _require_party(ad: _Kind, info: Optional[dict], rec: dict, ctx: dict) -> Optional[str]:
    role = ad.role(info, rec, ctx) if info else None
    if role is None:
        # Same answer for "not yours" and "doesn't exist": a stranger can't
        # learn that a team bid on a player by probing ids.
        raise HTTPException(404, "Thread not found")
    return role


# ── notices ───────────────────────────────────────────────────────────────────

def _recipients(ad: _Kind, rec: dict, ctx: dict, author: str) -> set[str]:
    """Who hears about a new message: the team's front office, the agent, and
    the committee once it has the player. The head hears only while no agent
    holds the player, so a team's message to nobody still reaches someone,
    without the head getting every line of every negotiation."""
    members = load_members()
    team_role = rec["team"].lower()
    out = {n for n, m in members.items() if team_role in (m.get("roles") or [])}
    agent = ad.agent(rec, ctx)
    if agent:
        out.add(agent)
    else:
        out |= {n for n, m in members.items() if ad.head_role in (m.get("roles") or [])}
    out |= set(ad.committee(rec, ctx))
    out.discard(author)
    return {n for n in out if n in members}


def _notify(ad: _Kind, rec: dict, ctx: dict, author: str):
    title = ad.title(rec)
    ref = f"thread:{_key(ad.name, rec['id'])}"
    link = f"{ad.link}?thread={ad.name}:{rec['id']}"
    for name in _recipients(ad, rec, ctx, author):
        inbox.notify_member(
            name, f"{author} wrote in the {title} thread", link=link, ref=ref,
            stack=lambda n, t=title: f"{n} new messages in the {t} thread")
    fo_hooks.negotiation(rec["team"], title, author, link, ref)


# ── endpoints ─────────────────────────────────────────────────────────────────

class MessageIn(BaseModel):
    text: str


def _thread_payload(ad: _Kind, rec: dict, ctx: dict, info: Optional[dict],
                    role: Optional[str]) -> dict:
    name = (info or {}).get("name")
    head = bool(info) and _is_kind_head(ad, info)
    items = _timeline(ad, rec, ctx, show_hidden=head)
    last_read = _load_reads().get(name, {}).get(_key(ad.name, rec["id"])) if name else None
    return {
        "kind": ad.name, "id": rec["id"], "number": rec.get("number"),
        "player": rec["player"], "team": rec["team"], "status": rec["status"],
        "title": ad.title(rec), "open": _is_open(rec),
        "can_post": role is not None and _is_open(rec),
        "can_moderate": head,
        "can_publish": head and not _is_open(rec) and not _still_contested(rec, ctx),
        "published": rec.get("published"),
        "my_role": role, "last_read": last_read,
        "unread": _unread(items, name, last_read) if name else 0,
        "agent": ad.agent(rec, ctx),
        "items": items,
    }


@router.get("/api/fa/threads/{kind}/{rec_id}")
def get_thread(kind: str, rec_id: str, info: Optional[dict] = Depends(_optional_info)):
    """The whole thread, oldest first. A published thread is public; any other
    one answers only its parties."""
    ad = _adapter(kind)
    ctx, _, rec = _find(ad, rec_id)
    role = ad.role(info, rec, ctx) if info else None
    if role is None and not _is_public(rec, ctx):
        raise HTTPException(404, "Thread not found")
    return _thread_payload(ad, rec, ctx, info, role)


@router.post("/api/fa/threads/{kind}/{rec_id}/messages")
def post_message(kind: str, rec_id: str, body: MessageIn, info: dict = Depends(get_token_info)):
    ad = _adapter(kind)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Write something first")
    if len(text) > MAX_TEXT:
        raise HTTPException(422, f"Keep it under {MAX_TEXT} characters")
    with ad.lock:
        ctx, idx, rec = _find(ad, rec_id)
        role = _require_party(ad, info, rec, ctx)
        if not _is_open(rec):
            raise HTTPException(409, "This negotiation is over, so the thread is closed")
        msg = {"id": secrets.token_hex(4), "at": fa._now(), "by": info["name"],
               "role": role, "text": text}
        rec.setdefault("messages", []).append(msg)
        ad.save(ctx["records"])
    _mark_read(info["name"], ad.name, rec_id, msg["at"])
    log_write(info, f"POST fa/threads/{kind}/{rec_id}/messages")
    _notify(ad, rec, ctx, info["name"])
    return _message_item(msg, True)


@router.post("/api/fa/threads/{kind}/{rec_id}/read")
def mark_read(kind: str, rec_id: str, info: dict = Depends(get_token_info)):
    """Marks the thread read for this member, and clears its inbox notice."""
    ad = _adapter(kind)
    ctx, _, rec = _find(ad, rec_id)
    _require_party(ad, info, rec, ctx)
    at = fa._now()
    _mark_read(info["name"], ad.name, rec_id, at)
    ref = f"thread:{_key(ad.name, rec_id)}"
    inbox.mark_read_where(lambda it: it.get("ref") == ref, username=info["name"])
    return {"ok": True, "last_read": at}


@router.post("/api/fa/threads/{kind}/{rec_id}/messages/{msg_id}/hide")
def hide_message(kind: str, rec_id: str, msg_id: str, hidden: bool = True,
                 info: dict = Depends(get_token_info)):
    """The head (or admin) hides a message, or shows it again. Kept in storage
    and marked, never deleted; nobody can edit or delete their own."""
    ad = _adapter(kind)
    if not _is_kind_head(ad, info):
        raise HTTPException(403, f"'{ad.head_role}' role required")
    with ad.lock:
        ctx, idx, rec = _find(ad, rec_id)
        msg = next((m for m in rec.get("messages") or [] if m["id"] == msg_id), None)
        if msg is None:
            raise HTTPException(404, "Message not found")
        if hidden:
            msg["hidden"] = {"at": fa._now(), "by": info["name"]}
        else:
            msg.pop("hidden", None)
        ad.save(ctx["records"])
    log_write(info, f"POST fa/threads/{kind}/{rec_id}/messages/{msg_id}/hide — {hidden}")
    return _message_item(msg, True)


@router.post("/api/fa/threads/{kind}/{rec_id}/publish")
def publish_thread(kind: str, rec_id: str, published: bool = True,
                   info: dict = Depends(get_token_info)):
    """The head makes a decided negotiation public, or private again (owner's
    call, 2026-12-21). Only once it's over: publishing a live one would show
    rival teams a bid while they can still answer it. Hidden messages stay
    hidden."""
    ad = _adapter(kind)
    if not _is_kind_head(ad, info):
        raise HTTPException(403, f"'{ad.head_role}' role required")
    with ad.lock:
        ctx, idx, rec = _find(ad, rec_id)
        if published and _is_open(rec):
            raise HTTPException(409, "Publish a thread once the negotiation is over")
        if published and rec.get("awaiting_trade"):
            raise HTTPException(409, "This extension is waiting on its trade. Publish once the trade is done.")
        if published and _still_contested(rec, ctx):
            raise HTTPException(409, "Other offers on this player are still live — "
                                     "publish once the decision is made")
        if published and rec["status"] == "draft":
            raise HTTPException(409, "A draft has no thread")
        rec["published"] = {"at": fa._now(), "by": info["name"]} if published else None
        ad.save(ctx["records"])
    log_write(info, f"POST fa/threads/{kind}/{rec_id}/publish — {published}")
    return {"ok": True, "published": rec["published"]}


def _summary(ad: _Kind, rec: dict, ctx: dict, name: Optional[str], role: Optional[str],
             reads: dict) -> dict:
    items = _timeline(ad, rec, ctx, show_hidden=False)
    last = items[-1] if items else None
    last_read = reads.get(_key(ad.name, rec["id"])) if name else None
    preview = None
    if last:
        preview = {"at": last["at"], "by": last.get("by"), "type": last["type"],
                   "text": (last.get("text") or "")[:140] if not last.get("hidden") else None}
    return {"kind": ad.name, "id": rec["id"], "player": rec["player"], "team": rec["team"],
            "title": ad.title(rec), "status": rec["status"], "open": _is_open(rec),
            "my_role": role, "published": rec.get("published"),
            "unread": _unread(items, name, last_read) if name else 0,
            "messages": sum(1 for i in items if i["type"] == "message"),
            "last": preview}


def _recent(rec: dict) -> bool:
    if _is_open(rec):
        return True
    ended = fa._parse_ts(rec.get("archived_at") or rec.get("updated_at"))
    if not ended:
        return False
    return ended > datetime.now(timezone.utc) - timedelta(days=CLOSED_LIST_DAYS)


@router.get("/api/fa/threads/mine")
def my_threads(info: dict = Depends(get_token_info)):
    """Every thread this member is a party to: live ones, plus ones that ended
    in the last 30 days. Feeds the Negotiations list and the unread dots."""
    name = info["name"]
    reads = _load_reads().get(name, {})
    out = []
    for ad in _ADAPTERS.values():
        ctx = ad.ctx()
        for rec in ctx["records"]:
            if rec["status"] == "draft" or not _recent(rec):
                continue
            role = ad.role(info, rec, ctx)
            if role is None:
                continue
            out.append(_summary(ad, rec, ctx, name, role, reads))
    # Newest activity first, then unread ahead of read, then open ahead of
    # closed: each sort is stable, so the last one applied ranks highest.
    out.sort(key=lambda t: (t["last"] or {}).get("at") or "", reverse=True)
    out.sort(key=lambda t: t["unread"] == 0)
    out.sort(key=lambda t: not t["open"])
    return out


@router.get("/api/fa/threads/published")
def published_threads():
    """Public: every thread a head has published, newest first."""
    out = []
    for ad in _ADAPTERS.values():
        ctx = ad.ctx()
        out += [_summary(ad, rec, ctx, None, None, {})
                for rec in ctx["records"] if _is_public(rec, ctx)]
    out.sort(key=lambda t: t["published"]["at"], reverse=True)
    return out
