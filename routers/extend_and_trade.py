"""Extend-and-trades (rulebook § 6.2): a trade that only happens if a player
in it agrees to an extension first. nbn-api/docs/extend-and-trade.md.

Two records that already have their own pipelines, tied together: a PO-EXT
proposal of kind `extend_and_trade` (poext.py) and a TRC trade request
(trade_requests.py). In order:

1. The team that has the player drafts the extension and builds the trade on it.
2. Every team consents to the trade, extension included. → `awaiting_extension`
3. That team submits the extension, and PO-EXT votes on it.
4. Agreed: nothing is written yet, and the trade goes to the TRC for its vote.
5. The TRC finalizes: the extension and the trade are written together.

If either half dies, so does the other. The proposal holds `trade_request_id`,
and `awaiting_trade` from step 4 to step 5; the request holds `extension`, a
copy of the terms its teams consented to.

Lock order: `poext._poext_lock`, then `trade_requests._trc_lock`, then
`transactions._txn_lock`. Every write to a request takes the first two
(`trade_requests._locked`), so a function here called with `_poext_lock` held
can read a request and act on it. Functions that change a record return what
to announce, so the caller does that once its locks are off.
"""

import logging
from typing import Optional

from fastapi import HTTPException

from . import fo_hooks, inbox, poext, poext_notify, trade_requests as tr, trc_notify
from .transactions import TradeIn, _extension_fact_sheet, _require_validatable, _validate_extension

logger = logging.getLogger(__name__)

KIND = "extend_and_trade"
_TERMS = ("kind", "contract", "bird_rights_type", "eaps_assumption", "promises", "pitch")
# What the acquiring team takes on. A change to one needs every team's consent again.
_CONSENTED_TERMS = ("contract", "promises")


def _snapshot(p: dict) -> dict:
    return {"proposal_id": p["id"], "number": p["number"], "player": p["player"], "team": p["team"],
            **{k: p.get(k) for k in _TERMS}}


def _proposal(item: dict) -> Optional[dict]:
    pid = (item.get("extension") or {}).get("proposal_id")
    return next((p for p in poext._load_proposals() if p["id"] == pid), None) if pid else None


def _request(p: dict) -> Optional[dict]:
    rid = p.get("trade_request_id")
    return next((r for r in tr._load_store()["items"] if r["id"] == rid), None) if rid else None


def _open_request(p: dict) -> Optional[dict]:
    item = _request(p)
    return item if item and item["status"] not in tr._TERMINAL_STATUSES else None


def _trade_link(item: dict) -> str:
    return trc_notify.trade_path(item)


def destination(item: dict) -> Optional[str]:
    """The team the extended player goes to."""
    ext = item.get("extension") or {}
    return next((t["to_team"] for t in item["trade"]["transfers"] if t["from_team"].upper() == ext.get("team")
                 and any(a.get("type") == "player" and a.get("slug") == ext.get("player") for a in t["assets"])), None)


def _set_request(item_id: str, change) -> dict:
    """Change one request in its file. The caller holds `_poext_lock`."""
    with tr._trc_lock:
        store = tr._load_store()
        item = store["items"][tr._find(store, item_id)]
        change(item)
        item["updated_at"] = tr._now()
        tr._save_store(store)
    return item


def _history(item: dict, info: dict, action: str, **extra) -> None:
    item["history"].append({"at": tr._now(), "by": info["name"], "action": action, **extra})


# ── called by poext.py, holding `_poext_lock` ─────────────────────────────────

def view(p: dict) -> dict:
    """The proposal with where its trade stands, for the pages that show it."""
    item = _request(p)
    if not item:
        return p
    return {**p, "trade": {"request_id": item["id"], "status": item["status"], "parties": item["parties"],
                           "to_team": destination(item), "link": _trade_link(item)}}


def trade_ctx(p: dict) -> dict:
    """What the extension's checks need to judge the team he is going to."""
    item = _open_request(p)
    return {"with_trade": TradeIn(**item["trade"])} if item else {}


def refuse_edit(p: dict, kind: Optional[str]) -> None:
    if kind is None or kind == p["kind"]:
        return
    if _open_request(p):
        raise HTTPException(409, "This extension is tied to a trade, so it has to stay an extend-and-trade. "
                                 "Withdraw the trade first.")
    if p["status"] == "returned" and KIND in (kind, p["kind"]):
        raise HTTPException(409, "A submitted extension can't become an extend-and-trade, or stop being one")


def refuse_delete(p: dict) -> None:
    if _open_request(p):
        raise HTTPException(409, "This extension is tied to a trade. Withdraw the trade first, "
                                 "then you can delete it.")


def refuse_submit(p: dict) -> None:
    """§ 6.2: the pitch for an extend-and-trade goes in on the other team's
    behalf, so there has to be a trade, and every team has to have agreed."""
    if p["kind"] != KIND:
        return
    item = _open_request(p)
    if not item:
        raise HTTPException(422, "An extend-and-trade needs its trade first. Build it in the trade builder and "
                                 "tie it to this extension; you can submit this once every team consents.")
    if p["status"] == "draft" and item["status"] != "awaiting_extension":
        waiting = [t for t, c in item["consents"].items() if not c["consented"]]
        raise HTTPException(422, "You can submit this once every team consents to the trade. "
                                 f"Still waiting on {', '.join(waiting)}.")


def terms_changed(p: dict, info: dict) -> Optional[dict]:
    """Copy the proposal's terms onto its request. If the contract or the
    promises changed, every team has to consent again: returns the request
    then, for `announce_terms_changed`."""
    item = _open_request(p)
    if not item or item["extension"] == _snapshot(p):
        return None
    new = _snapshot(p)
    again = any(item["extension"].get(k) != new[k] for k in _CONSENTED_TERMS)

    def change(it):
        it["extension"] = new
        if again:
            it["status"] = "awaiting_consent"
            it["consents"] = {t: {"consented": False, "by": None, "at": None} for t in it["parties"]}
            _history(it, info, "extension_changed")
    item = _set_request(item["id"], change)
    return item if again else None


def announce_terms_changed(item: Optional[dict]) -> None:
    if not item:
        return
    name = poext._player_display_name(item["extension"]["player"])
    for team in item["parties"]:
        inbox.notify_team(team, f"The terms of {name}'s extension in the {trc_notify.trade_name(item)} changed. "
                                "Your team's consent is needed again.", link=_trade_link(item))
    fo_hooks.trade_changed(item)


def refuse_agreed(p: dict) -> Optional[dict]:
    """The request an agreed extension will wait on, or None for an ordinary
    extension. Refuses while the trade isn't waiting for this answer."""
    if p["kind"] != KIND:
        return None
    item = _open_request(p)
    if not item:
        raise HTTPException(409, "The trade this extension depends on isn't open any more")
    if item["status"] != "awaiting_extension":
        waiting = [t for t, c in item["consents"].items() if not c["consented"]]
        raise HTTPException(409, "The extension's terms changed, and the trade needs every team's consent again "
                                 f"before this can be agreed. Still waiting on {', '.join(waiting)}.")
    return item


def extension_agreed(item: dict, info: dict) -> dict:
    def change(it):
        it["status"] = "balloting"
        _history(it, info, "extension_agreed")
    return _set_request(item["id"], change)


def announce_agreed(item: dict) -> None:
    name = poext._player_display_name(item["extension"]["player"])
    tr.announce_ballot(item, f"{name} agreed to the extension in the {trc_notify.trade_name(item)}.")


def extension_closed(p: dict, info: dict, reason: str) -> Optional[dict]:
    """The player said no, or the committee voided the proposal: the trade
    was never submitted without it (§ 6.2), so it closes."""
    item = _open_request(p)
    if not item:
        return None

    def change(it):
        it["status"] = "withdrawn"
        it["withdrawn"] = {"at": tr._now(), "by": info["name"], "reason": reason, "cause": "extension"}
        _history(it, info, "withdrawn", reason=reason)
    return _set_request(item["id"], change)


def announce_closed(item: Optional[dict]) -> None:
    if item:
        tr._tell_parties(item, f"The {trc_notify.trade_name(item)} is off. {item['withdrawn']['reason']}")


def reopen_with_extension(p: dict, info: dict) -> Optional[dict]:
    """The proposal is being brought back (a restore, or a reopened vote), so
    its trade has to come back too. Refuses if the trade can't."""
    if p["kind"] != KIND or not p.get("trade_request_id"):
        return None
    if p["status"] == "lapsed":
        raise HTTPException(409, "The trade this extension depended on fell through, so it can't be reopened. "
                                 "The team can propose a new one.")
    item = _request(p)
    status = (item or {}).get("status")
    if status == "withdrawn" and (item["withdrawn"] or {}).get("cause") == "extension":
        def change(it):
            it["status"] = ("awaiting_extension" if all(c["consented"] for c in it["consents"].values())
                            else "awaiting_consent")
            it["withdrawn"] = None
            _history(it, info, "reopened")
    elif status in ("balloting", "ready_to_finalize"):
        def change(it):
            _history(it, info, "extension_reopened", ballots=it["ballots"])
            it["status"], it["ballots"] = "awaiting_extension", {}
    else:
        raise HTTPException(409, f"The trade this extension depends on is {status or 'gone'}, "
                                 "so the extension can't be brought back")
    return _set_request(item["id"], change)


def announce_reopened(item: Optional[dict]) -> None:
    if not item:
        return
    name = poext._player_display_name(item["extension"]["player"])
    tr._tell_parties(item, f"The {trc_notify.trade_name(item)} is open again. "
                           f"{name}'s extension is back with the Player Decision Committee.")


# ── called by trade_requests.py, holding both locks ───────────────────────────

def link(proposal_id: str, body, info: dict) -> dict:
    """The copy of the proposal a new request carries, or a refusal."""
    p = next((p for p in poext._load_proposals() if p["id"] == proposal_id), None)
    if not p:
        raise HTTPException(404, "Extension proposal not found")
    poext._require_team_role(info, p["team"])
    name = poext._player_display_name(p["player"])
    if p["kind"] != KIND:
        raise HTTPException(422, f"{name}'s extension isn't set up as an extend-and-trade. "
                                 "Change its kind on the extensions page first.")
    if p["status"] != "draft":
        raise HTTPException(409, f"{name}'s extension is {p['status']}. Only a draft can be tied to a trade.")
    if _open_request(p):
        raise HTTPException(409, f"{name}'s extension is already tied to another trade")
    snap = _snapshot(p)
    if not destination({"extension": snap, "trade": body.model_dump()}):
        raise HTTPException(422, f"{p['team']} doesn't send {name} anywhere in this trade")
    return snap


def set_link(proposal_id: str, request_id: Optional[str]) -> None:
    proposals = poext._load_proposals()
    _, p = poext._find_proposal(proposals, proposal_id)
    p["trade_request_id"] = request_id
    poext._save_proposals(proposals)


def live_check(item: dict, ctx: dict) -> Optional[dict]:
    """The extension's own checks, on the books of the team he is going to."""
    if not item.get("extension"):
        return None
    p = _proposal(item)
    if not p:
        return {"status": None, "legal": False, "checks": [], "fact_sheet": None}
    details, ctx = poext._extension_details(p), {**ctx, "with_trade": TradeIn(**item["trade"])}
    try:
        _require_validatable(details.team, details.player, ctx)
    except HTTPException:
        return {"status": p["status"], "legal": False, "checks": [], "fact_sheet": None}
    checks = _validate_extension(details, ctx)
    return {"status": p["status"],
            "legal": not any(not c.passed and c.level == "error" for c in checks),
            "checks": [c.model_dump() for c in checks],
            "fact_sheet": _extension_fact_sheet(details, ctx)}


def announce_consented(item: dict) -> None:
    """Every team is in: it's the player's answer next, not the TRC's."""
    ext = item["extension"]
    name, team, trade = poext._player_display_name(ext["player"]), ext["team"], trc_notify.trade_name(item)
    p = _proposal(item) or {}
    if p.get("status") == "draft":
        tr._tell_parties(item, f"Every team has consented to the {trade}. {team} now submits {name}'s extension, "
                               "and the trade goes to the TRC if the player agrees.")
        inbox.notify_team(team, f"You can submit {name}'s extension now. The {trade} waits on the answer.",
                          link="/extensions")
    else:
        tr._tell_parties(item, f"Every team has consented to the {trade} again. "
                               f"It goes to the TRC if {name} agrees to the extension.")


def trade_closed(item: dict, info: dict, reason: str) -> Optional[tuple[dict, str]]:
    """The trade was withdrawn or rejected. A draft goes back to being the
    team's own; one the committee has is voided; one the player already agreed
    to lapses, unwritten. Returns (proposal, what to tell the team)."""
    if not item.get("extension"):
        return None
    proposals = poext._load_proposals()
    p = next((p for p in proposals if p["id"] == item["extension"]["proposal_id"]), None)
    if not p:
        return None
    now, was = poext._now(), p["status"]
    if was == "draft":
        p["trade_request_id"] = None
        text = "The trade it was tied to is off. It's still a draft."
    elif was in poext.VOIDABLE_STATUSES:
        p["void"] = {"at": now, "by": info["name"], "reason": reason, "from_status": was}
        p["status"] = "voided"
        text = f"Your proposal was voided: {reason}"
    elif p.get("awaiting_trade"):
        p["awaiting_trade"], p["status"] = None, "lapsed"
        votes = poext._load_votes()
        final = poext._vote_node(votes, p["player"], p["id"]).get("final")
        if final:
            final["awaiting_trade"] = None
            final["lapsed"] = {"at": now, "by": info["name"], "reason": reason}
            poext._save_votes(votes)
        text = f"The agreed extension won't go through: {reason}"
    else:
        return None
    if was != "draft":
        p["history"].append({"ts": now, "actor": info["name"], "from": was, "to": p["status"], "reason": reason})
    p["updated_at"] = now
    poext._save_proposals(proposals)
    return p, text


def announce_trade_closed(closed: Optional[tuple[dict, str]]) -> None:
    if not closed:
        return
    p, text = closed
    if p["status"] == "voided":
        poext_notify.notify_proposal_voided(p)
    _tell_team(p, text)


def _tell_team(p: dict, text: str) -> None:
    fo_hooks.extension(p, text)
    who = p.get("submitted_by") or p.get("created_by")
    if who:
        inbox.notify_member(who, f"{poext._player_display_name(p['player'])}'s extension: {text}", link="/extensions")


def ready_to_write(item: dict) -> Optional[dict]:
    """The agreed proposal a finalized trade writes, or None without one."""
    if not item.get("extension"):
        return None
    p = _proposal(item)
    if not p or p["status"] != "agreed" or not p.get("awaiting_trade"):
        raise HTTPException(409, "The extension this trade depends on hasn't been agreed to")
    return p


def written(p: dict, txn_id: str) -> None:
    proposals = poext._load_proposals()
    _, p = poext._find_proposal(proposals, p["id"])
    p["awaiting_trade"] = None
    p["updated_at"] = poext._now()
    votes = poext._load_votes()
    final = poext._vote_node(votes, p["player"], p["id"]).get("final")
    if final:
        final.update(awaiting_trade=None, txn_id=txn_id)
        poext._save_votes(votes)
    poext._save_proposals(proposals)


def announce_written(p: dict, item: dict) -> None:
    poext_notify.announce_agreed(p["player"], p, to_team=destination(item))
    _tell_team(p, "It's official. The trade it was tied to went through.")
