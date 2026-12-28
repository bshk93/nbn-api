"""Trade Request Committee (TRC) — nbn-today/docs/trc-trade-pipeline.md.

A team proposes a trade (built and validated in the trade builder,
POST'd here as exactly the body `/api/validate/trade` already accepts), every
named team consents (or counters, which starts the consents over), three `trc` members ballot on fairness — legality is
already `_validate_trade`'s job, re-run live on every read rather than stored,
since a request must keep passing it for as long as it sits open, not just at
submission — and a `trc_head` finalizes it (or any `trc` member, when a head is
among the approvals), which really applies the trade via
`transactions.apply_trade`, the same helper `POST /api/transactions`' own
trade branch uses. A finalized TRC trade is indistinguishable from one entered
directly by `rosters`: same ledger shape, same Discord post.

Until every team has consented, a trade is between its teams: the TRC, its head
and admins outside those teams get the same 404 as a stranger (ruled
2026-12-28). After that the TRC sees the agreed trade, but never the teams'
chat (`messages`, routers/negotiation.py) or the versions they passed on.
"""

import json
import logging
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import season_clock

from . import extend_and_trade as ent, fo_hooks, inbox, poext, trade_votes, trc_notify
from .constants import TRADE_REQUESTS_FILE
from .storage import _load_json, _save_json, log_write
from .auth import get_token_info, has_role, load_members, require_role, is_front_office
from .transactions import (
    TradeValidateInput, TradeIn,
    _validation_ctx, _require_trade_validatable, _validate_trade,
    _trade_leg_ownership_problems, _build_team_map, load_picks,
    _load_conveyance_store_for_shadow_check, apply_trade, _trade_fact_sheet,
    _describe_pick_claims, _normalize_trade_assets, _trade_ownership_problems_now,
)
from .league_time import LEAGUE_TZ, league_today_str

router = APIRouter()
logger = logging.getLogger(__name__)

_trc_lock = threading.Lock()


@contextmanager
def _locked():
    """Both locks a write to a request takes. A linked extension can change
    with it, and extend_and_trade.py sets the order: PO-EXT's first."""
    with poext._poext_lock, _trc_lock:
        yield


# A fixed count, not a fraction of assigned members — TRC has no per-request
# sub-committee assignment (unlike PDC/POEXT's per-player ballot rosters);
# any `trc` holder may vote on any open request. Decided 2026-09-20: three
# approvals is a floor to clear the ballot stage, not a majority of the
# committee's actual size.
APPROVALS_NEEDED = 3

# The league's trade number ("Trade 52:" in #transactions), counted per league
# year and assigned when a trade is finalized, not when it is proposed. 26-27
# started with 51 trades already numbered by hand in #transactions, so its
# count carries on from there; every later year starts at 1.
_TRADE_NUMBER_SEED = {"26-27": 51}

_TERMINAL_STATUSES = {"finalized", "rejected", "withdrawn"}


def _load_store() -> dict:
    return _load_json(TRADE_REQUESTS_FILE, {"seq": 0, "items": []})


def _save_store(store: dict):
    _save_json(TRADE_REQUESTS_FILE, store)


def _find(store: dict, request_id: str, info: Optional[dict] = None) -> int:
    """`info` is the member asking: a request they may not see is a 404 to
    them, the same answer as one that doesn't exist."""
    idx = next((i for i, r in enumerate(store["items"]) if r["id"] == request_id), None)
    if idx is None or (info is not None and not _can_see(info, store["items"][idx])):
        raise HTTPException(status_code=404, detail="Trade request not found")
    return idx


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parties(transfers) -> list[str]:
    teams: set[str] = set()
    for tr in transfers:
        teams.add(tr.from_team.upper())
        teams.add(tr.to_team.upper())
    return sorted(teams)


def _refuse_if_terminal(item: dict):
    if item["status"] in _TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail=f"Request is already {item['status']}")


def _agreed_at(item: dict) -> Optional[str]:
    """When every team had consented to the terms as they stand, or None. New
    terms undo the consents, so only what came after them counts."""
    at = None
    for h in item["history"]:
        if h["action"] == "all_consented" and at is None:
            at = h["at"]
        elif h["action"] in ("extension_changed", "countered"):
            at = None
    return at


def _agreed_date(item: dict) -> Optional[str]:
    """The league day every team had consented by, or None before that. A trade
    agreed by the deadline can be finalized after it (§ 4.5)."""
    at = _agreed_at(item)
    if at is None:
        return None
    utc = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return utc.astimezone(LEAGUE_TZ).strftime("%Y-%m-%d")


def _refuse_if_unownable(trade: TradeIn) -> None:
    """Refuse a trade naming an asset its team doesn't have, or pick terms that
    can't be written. No vote or override gets past either at finalize, so
    nobody should be asked to agree to one."""
    problems = _trade_ownership_problems_now(trade)
    if problems:
        raise HTTPException(status_code=422, detail={
            "message": "This trade can't be made: " + "; ".join(problems),
            "ownership_problems": problems,
        })


def _live_check(item: dict) -> dict:
    """The legality + ownership snapshot, computed fresh on every call —
    never stored. A request has no expiry (decided 2026-09-20): instead it
    just has to keep passing this check for as long as it sits open. Legality
    (`_validate_trade`) and current-ownership (`_trade_leg_ownership_problems`,
    which `_validate_trade` itself never checks — see that function's
    docstring) are reported separately so the dashboard can distinguish "this
    trade is bad" from "one of these assets isn't here anymore"."""
    trade = TradeIn(**item["trade"])
    ctx = {**_validation_ctx(), "agreed_date": _agreed_date(item)}
    checks = _validate_trade(trade, ctx)
    legal = not any(not c.passed and c.level == "error" for c in checks)

    bios = ctx["bios"]
    team_map = _build_team_map()
    picks = load_picks()
    pick_index = {(int(p["YEAR"]), int(p["ROUND"]), p["ORIG"].upper()): p for p in picks}
    conveyance_store = _load_conveyance_store_for_shadow_check()
    ownership_problems = _trade_leg_ownership_problems(
        trade, bios, team_map, pick_index, conveyance_store)
    # A release that can't happen is never forceable (apply_trade refuses it),
    # so it's reported with the ownership problems rather than as an
    # overridable illegal check.
    release_problems = [c.message for c in checks
                        if c.check.startswith("trade_release_") and not c.passed]

    extension = ent.live_check(item, ctx)

    return {
        "legal": legal and not ownership_problems and (extension is None or extension["legal"]),
        "checks": [c.model_dump() for c in checks],
        "ownership_problems": ownership_problems,
        "release_problems": release_problems,
        # Each party's salary and roster before/after, from the same helpers
        # the checks used, so the dashboard shows the money without doing any
        # cap math of its own.
        "fact_sheet": _trade_fact_sheet(trade, ctx),
        # A linked extension's own checks and status; None without one.
        "extension": extension,
    }


def _approve_count(item: dict) -> int:
    return sum(1 for b in item["ballots"].values() if b["decision"] == "approve")


def _is_head(info: dict) -> bool:
    return has_role(info, "trc_head") or has_role(info, "admin")


def _head_approved(item: dict) -> bool:
    """Whether a TRC head's own vote is one of the approvals, which lets any
    `trc` member finalize (ruled 2026-12-27). Read from today's roles, so an
    admin who votes as a plain `trc` member doesn't count as a head."""
    members = load_members()
    return any(b["decision"] == "approve" and "trc_head" in ((members.get(name) or {}).get("roles") or [])
               for name, b in item["ballots"].items())


def _with_head_approved(item: dict) -> dict:
    """The request plus `head_approved`, worked out on read and never stored.
    Always False on a finished one, where there is nothing left to finalize."""
    return {**item, "head_approved": item["status"] not in _TERMINAL_STATUSES and _head_approved(item)}


def _without_talks(item: dict, info: Optional[dict]) -> dict:
    """The request without how it was negotiated. Nobody gets the chat or the
    past versions here: the parties read them in the thread. Anyone else also
    gets no sign that there was a counter."""
    item = {k: v for k, v in item.items() if k not in ("messages", "versions")}
    if info and _is_party(info, item):
        return item
    item.pop("version", None)
    last = max((n for n, h in enumerate(item["history"]) if h["action"] == "countered"), default=-1)
    return {**item, "history": item["history"][last + 1:]}


def _public_view(item: dict, info: Optional[dict] = None) -> dict:
    """The request as `info` may read it, with its live check. A finished request isn't checked:
    today's rosters say nothing about a deal that's already done or dead, and
    each check costs about 0.13s, so the list would slow with every trade.
    It keeps the block's shape, with `legal` None for "not judged"."""
    item = _with_head_approved(_without_talks(item, info))
    if item["status"] in _TERMINAL_STATUSES:
        return {**item, "validation": {"legal": None, "checks": [], "ownership_problems": [],
                                       "release_problems": [], "fact_sheet": None, "extension": None}}
    return {**item, "validation": _live_check(item)}


class TradeRequestCreate(TradeValidateInput):
    # An `extend_and_trade` draft the trade depends on (§ 6.2, extend_and_trade.py).
    extension_proposal_id: Optional[str] = None
    # Words to go with the offer. It becomes the author's message in the trade's
    # chat, so only the teams read it; it is never part of the stored trade.
    note: str = ""


class CounterBody(TradeRequestCreate):
    # The version being answered, so a counter can't replace terms its author
    # hasn't seen.
    base_version: int


class WithdrawBody(BaseModel):
    reason: str = ""


class BallotBody(BaseModel):
    decision: str
    note: str


class RejectBody(BaseModel):
    reason: str


class FinalizeBody(BaseModel):
    # Default (force=False) preserves today's behavior exactly: a trade that
    # has gone stale/illegal since consent 422s with no way through. force=True
    # is the deliberate override — trc_head judged the deal still worth
    # honoring — and requires a reason so there's a durable record of who
    # overrode what and why, same as apply_trade's own `_forced_checks` stamp.
    # Head only: a trc member finalizing on a head's approval can't force.
    force: bool = False
    override_reason: Optional[str] = None


def _is_party(info: dict, item: dict) -> bool:
    """Whether the member is in the front office of a team in the trade.
    `admin` alone doesn't count, and `is_front_office` lets admins through, so
    that role is left out of what it is asked."""
    plain = {**info, "roles": [r for r in info.get("roles", []) if r != "admin"]}
    return any(has_role(info, p.lower()) or is_front_office(plain, p) for p in item["parties"])


def _can_see(info: dict, item: dict) -> bool:
    """Its teams always can. The committee can once every team has agreed to
    the terms as they stand, and not before."""
    if _is_party(info, item):
        return True
    return _agreed_at(item) is not None and any(has_role(info, r) for r in ("admin", "trc", "trc_head"))


def version(item: dict) -> int:
    """Which terms the teams are on. Requests that never changed don't store it."""
    return item.get("version") or 1


def new_version(item: dict) -> None:
    """Keep the terms as they stand under `versions` and move to the next
    version, with every team's consent cleared. The caller then sets the new
    terms and adds the history entry."""
    item.setdefault("versions", []).append(
        {"version": version(item), "trade": item["trade"], "extension": item.get("extension")})
    item["version"] = version(item) + 1
    item["status"] = "awaiting_consent"
    item["consents"] = _no_consents(item["parties"])


def _no_consents(parties: list[str]) -> dict:
    return {p: {"consented": False, "by": None, "at": None} for p in parties}


def refuse_old_version(item: dict, seen: Optional[int]) -> None:
    """A page or Discord button that names no version is from before the first
    change, so it reads as version 1."""
    if (seen or 1) != version(item):
        raise HTTPException(status_code=409, detail="The terms of this trade have changed since you opened it. "
                                                    "Read the new ones first.")


def asset_key(a: dict) -> str:
    """One asset, compared by what it is. `claim` is a description the server
    writes, so it doesn't count."""
    return json.dumps({k: v for k, v in a.items() if v is not None and k != "claim"}, sort_keys=True)


def _terms_key(trade: dict) -> str:
    """A trade body, compared by what it does and not by the order it's in."""
    legs: dict[str, list] = {}
    for t in trade["transfers"]:
        legs.setdefault(f"{t['from_team'].upper()}>{t['to_team'].upper()}", []).extend(asset_key(a) for a in t["assets"])
    rest = {k: v for k, v in trade.items() if k not in ("transfers", "extension_proposal_id", "base_version")}
    return json.dumps([{k: sorted(v) for k, v in legs.items()}, rest], sort_keys=True)


def _tell_parties(item: dict, text: str) -> None:
    """An inbox notice to every team in the trade. Never fails the write it
    reports on, same as the Discord posts."""
    for p in item["parties"]:
        try:
            inbox.notify_team(p, text, link=trc_notify.trade_path(item))
        except Exception:
            logger.exception("trade request inbox notice failed")
    fo_hooks.trade_update(item, text)


@router.get("/api/trade-requests")
def list_trade_requests(team: Optional[str] = None, status: Optional[str] = None,
                        info: dict = Depends(get_token_info), checks: bool = True):
    """`checks=false` leaves out the `validation` block, for a caller that
    only counts requests (the sidebar badge, on every page)."""
    items = [i for i in _load_store()["items"] if _can_see(info, i)]
    if team:
        t = team.upper()
        items = [i for i in items if t in i["parties"]]
    if status:
        items = [i for i in items if i["status"] == status]
    items = sorted(items, key=lambda i: i["created_at"], reverse=True)
    return [_public_view(i, info) if checks else _with_head_approved(_without_talks(i, info)) for i in items]


@router.get("/api/trade-requests/{request_id}")
def get_trade_request(request_id: str, info: dict = Depends(get_token_info)):
    store = _load_store()
    return _public_view(store["items"][_find(store, request_id, info)], info)


def _checked_parties(body: TradeValidateInput, info: dict) -> list[str]:
    """The teams in a trade someone wants to propose or counter with, or a
    refusal if they can't, or if it could never go through. Also puts the
    body's assets in the form they are stored in."""
    ctx = _validation_ctx()
    _require_trade_validatable(body, ctx)
    parties = _parties(body.transfers)
    if not parties:
        raise HTTPException(status_code=422, detail="A trade requires at least one transfer")
    if not any(has_role(info, p.lower()) for p in parties):
        raise HTTPException(
            status_code=403,
            detail="Must hold a role for at least one team in this trade to propose it")

    _normalize_trade_assets(body)
    _refuse_if_unownable(body)
    bad_releases = [c.message for c in _validate_trade(body, ctx)
                    if c.check.startswith("trade_release_") and not c.passed]
    if bad_releases:
        raise HTTPException(status_code=422, detail={
            "message": "This trade's releases can't happen: " + "; ".join(bad_releases),
            "release_problems": bad_releases,
        })

    # What each band of a protected pick conveys, as it stands now: shown on
    # the request, and re-set by apply_trade when it is finalized.
    _describe_pick_claims(body)
    return parties


def _checked_note(body: TradeRequestCreate) -> str:
    """The note sent with a proposal or a counter, held to a chat message's limit."""
    from .negotiation import MAX_TEXT
    # Tests and Discord hand over a plain trade, which has no such field.
    note = (getattr(body, "note", "") or "").strip()
    if len(note) > MAX_TEXT:
        raise HTTPException(status_code=422, detail=f"Keep the note under {MAX_TEXT} characters")
    return note


def _add_note(item: dict, note: str, info: dict) -> None:
    """Put the note in the trade's chat, under the terms it came with."""
    if not note:
        return
    from . import negotiation
    item.setdefault("messages", []).append({
        "id": secrets.token_hex(4), "at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "by": info["name"], "role": "team", "text": note, **negotiation.TRADES.signature(info, item)})


def _note_line(note: str) -> str:
    return f' Their note: "{trc_notify._truncate(note, 300)}"' if note else ""


@router.post("/api/trade-requests")
def create_trade_request(body: TradeRequestCreate, info: dict = Depends(get_token_info)):
    note = _checked_note(body)
    parties = _checked_parties(body, info)
    now = _now()
    # Tests and Discord hand over a plain trade, which has no such field.
    proposal_id = getattr(body, "extension_proposal_id", None)
    with _locked():
        extension = ent.link(proposal_id, body, info) if proposal_id else None
        store = _load_store()
        store["seq"] += 1
        item = {
            "id": secrets.token_hex(8),
            "number": store["seq"],
            "status": "awaiting_consent",
            "created_by": info["name"],
            "created_at": now,
            "updated_at": now,
            "trade": body.model_dump(exclude={"extension_proposal_id", "note"}),
            "extension": extension,
            "parties": parties,
            # Every party, including the proposer's own team — one rule, no
            # auto-consent for whoever happened to click submit (decided
            # 2026-09-20). Since 2026-10-29 any front-office member can give
            # it, but it is still its own step.
            "consents": _no_consents(parties),
            "ballots": {},
            "rejected": None,
            "withdrawn": None,
            "finalized": None,
            "history": [{"at": now, "by": info["name"], "action": "created"}],
        }
        _add_note(item, note, info)
        store["items"].append(item)
        _save_store(store)
        if proposal_id:
            ent.set_link(proposal_id, item["id"])
    log_write(info, f"POST trade-requests — #{item['number']} {'/'.join(parties)}")

    # Fired outside the lock, same as notify_transaction — a Discord/inbox
    # problem must never delay or fail the write it's reporting on. Every
    # party is notified, the proposer's own team included: consent is needed
    # from every party (decision 7), and proposing doesn't give it. Skipping that team once left the first request with
    # nobody on the proposing side told it was waiting on them.
    for p in parties:
        if has_role(info, p.lower()):
            text = (f"{info['name']} proposed a trade involving {', '.join(parties)}. "
                    f"It still needs your team's consent.")
        else:
            text = (f"A trade involving {', '.join(parties)} has been proposed "
                    f"— your team's consent is needed.")
        inbox.notify_team(p, text + _note_line(note), link=trc_notify.trade_path(item))
    fo_hooks.trade_proposed(item, note=note)

    return _public_view(item, info)


@router.post("/api/trade-requests/{request_id}/counter")
def counter_trade_request(request_id: str, body: CounterBody, info: dict = Depends(get_token_info)):
    """New terms for a trade its teams are still talking about. The request
    keeps its page and its chat, and every team has to consent again, the one
    countering included."""
    # Looked up before the trade is checked: a stranger gets the 404 whatever
    # they sent.
    store = _load_store()
    _find(store, request_id, info)
    note = _checked_note(body)
    parties = _checked_parties(body, info)
    trade = body.model_dump(exclude={"extension_proposal_id", "base_version", "note"})
    now = _now()
    with _locked():
        store = _load_store()
        item = store["items"][_find(store, request_id, info)]
        _refuse_if_terminal(item)
        if item["status"] != "awaiting_consent":
            raise HTTPException(status_code=409, detail="Every team has already consented, so it can't be countered. "
                                                        "Withdraw it and propose a new one.")
        refuse_old_version(item, body.base_version)
        # A team added now would be shown a chat it wasn't part of.
        if parties != item["parties"]:
            raise HTTPException(status_code=422, detail=f"A counter stays between {', '.join(item['parties'])}. "
                                                        "Propose a new trade to add or drop a team.")
        linked = item.get("extension")
        if body.extension_proposal_id and body.extension_proposal_id != (linked or {}).get("proposal_id"):
            raise HTTPException(status_code=422, detail="A counter can't tie the trade to an extension. "
                                                        "Withdraw it and propose a new one.")
        if linked and not ent.destination({"extension": linked, "trade": trade}):
            raise HTTPException(status_code=422, detail=f"This trade depends on {linked['team']} sending "
                                                        f"{poext._player_display_name(linked['player'])}. Keep him in it, "
                                                        "or withdraw it and propose a new one.")
        # Read through the model, so a field added since it was stored isn't a difference.
        if _terms_key(TradeValidateInput(**item["trade"]).model_dump()) == _terms_key(trade):
            raise HTTPException(status_code=422, detail="That's the same trade. Change something first.")
        new_version(item)
        item["trade"] = trade
        item["history"].append({"at": now, "by": info["name"], "action": "countered", "version": version(item)})
        _add_note(item, note, info)
        item["updated_at"] = now
        _save_store(store)
    log_write(info, f"POST trade-requests/{request_id}/counter — version {version(item)}")
    for p in item["parties"]:
        inbox.notify_team(p, f"{info['name']} countered in the {trc_notify.trade_name(item)}. "
                             "Your team's consent is needed for the new terms." + _note_line(note), link=trc_notify.trade_path(item))
    fo_hooks.trade_changed(item, countered_by=info["name"], note=note)
    return _public_view(item, info)


@router.post("/api/trade-requests/{request_id}/consent")
def consent_trade_request(request_id: str, info: dict = Depends(get_token_info), version: Optional[int] = None):
    """`version` is the one the member was looking at."""
    now = _now()
    ready_for_ballot = ready_for_extension = False
    with _locked():
        store = _load_store()
        item = store["items"][_find(store, request_id, info)]
        _refuse_if_terminal(item)
        # Any front-office member (owner, GM, coach) consents for their team:
        # the team role, not owner tenure (changed 2026-10-29).
        owned = [p for p in item["parties"] if has_role(info, p.lower())]
        if not owned:
            raise HTTPException(status_code=403, detail="Must hold a role for a party team to consent")
        refuse_old_version(item, version)
        _refuse_if_unownable(TradeIn(**item["trade"]))
        for p in owned:
            item["consents"][p] = {"consented": True, "by": info["name"], "at": now}
            item["history"].append({"at": now, "by": info["name"], "action": "consented", "team": p})
        if item["status"] == "awaiting_consent" and all(c["consented"] for c in item["consents"].values()):
            # An extend-and-trade waits for the player's answer before the TRC sees it.
            linked = bool(item.get("extension"))
            item["status"] = "awaiting_extension" if linked else "balloting"
            item["history"].append({"at": now, "by": info["name"], "action": "all_consented"})
            ready_for_extension, ready_for_ballot = linked, not linked
        item["updated_at"] = now
        _save_store(store)
    log_write(info, f"POST trade-requests/{request_id}/consent")
    fo_hooks.trade_consented(item, owned)

    if ready_for_ballot:
        announce_ballot(item, f"Every team has consented to the {trc_notify.trade_name(item)}.")
    if ready_for_extension:
        ent.announce_consented(item)
    return _public_view(item, info)


def announce_ballot(item: dict, why: str) -> None:
    """Tell the TRC a request is theirs to vote on, and the teams that it is.
    `why` is what just happened."""
    text = f"The {trc_notify.trade_name(item)} has every party's consent and is ready for a vote."
    # Both roles, not just trc — notify_team/notify_role check a member's
    # literal roles list, not ROLE_IMPLIES, so a trc_head-only member
    # would otherwise never hear about it (see docs/trc-trade-pipeline.md).
    inbox.notify_role("trc", text, link=trc_notify.trade_path(item))
    inbox.notify_role("trc_head", text, link=trc_notify.trade_path(item))
    _tell_parties(item, f"{why} It's with the TRC for a vote.")
    trc_notify.notify_ready_for_vote(_public_view(item), APPROVALS_NEEDED)


@router.post("/api/trade-requests/{request_id}/withdraw")
def withdraw_trade_request(request_id: str, body: WithdrawBody, info: dict = Depends(get_token_info)):
    now = _now()
    with _locked():
        store = _load_store()
        item = store["items"][_find(store, request_id, info)]
        _refuse_if_terminal(item)
        allowed = has_role(info, "trc_head") or has_role(info, "admin") or \
            any(has_role(info, p.lower()) for p in item["parties"])
        if not allowed:
            raise HTTPException(status_code=403, detail="Must hold a role for a party team, or be trc_head, to withdraw")
        item["status"] = "withdrawn"
        item["withdrawn"] = {"at": now, "by": info["name"], "reason": body.reason}
        item["history"].append({"at": now, "by": info["name"], "action": "withdrawn", "reason": body.reason})
        item["updated_at"] = now
        _save_store(store)
        why = f" Reason: {body.reason.strip()}" if body.reason.strip() else ""
        closed = ent.trade_closed(item, info, f"The trade it depends on was withdrawn.{why}")
    log_write(info, f"POST trade-requests/{request_id}/withdraw")
    _tell_parties(item, f"{info['name']} withdrew the {trc_notify.trade_name(item)}.{why}")
    ent.announce_trade_closed(closed)
    return _public_view(item, info)


@router.put("/api/trade-requests/{request_id}/ballot")
def ballot_trade_request(request_id: str, body: BallotBody, info: dict = Depends(get_token_info)):
    # Deliberately `has_role`, not `require_role`/`require_any_role` — a
    # ballot is a judgment call a committee member makes, not an
    # administrative action, so `admin` is not waved through it (decided
    # 2026-09-20; admin can still reject/finalize below, same as every other
    # head-power in this codebase).
    if not has_role(info, "trc"):
        raise HTTPException(status_code=403, detail="'trc' role required")
    if body.decision not in ("approve", "reject"):
        raise HTTPException(status_code=422, detail="decision must be 'approve' or 'reject'")
    if not body.note.strip():
        raise HTTPException(status_code=422, detail="note is required — votes judge fairness, not just legality")

    now = _now()
    with _locked():
        store = _load_store()
        item = store["items"][_find(store, request_id, info)]
        if item["status"] not in ("balloting", "ready_to_finalize"):
            raise HTTPException(status_code=422, detail=f"Request is {item['status']}, not open for a vote")
        if body.decision == "approve":
            _refuse_if_unownable(TradeIn(**item["trade"]))
        # Re-voting overwrites rather than appending — same convention PDC/POEXT
        # use, freely revisable until finalized.
        item["ballots"][info["name"]] = {"decision": body.decision, "note": body.note.strip(), "at": now}
        item["history"].append({"at": now, "by": info["name"], "action": f"ballot:{body.decision}"})
        # A reject ballot never auto-rejects (decided 2026-09-20) — only
        # trc_head's own /reject does that. It can take a request back below
        # the approvals it needs, which reopens the vote (ruled 2026-12-24).
        just_ready = item["status"] == "balloting" and _approve_count(item) >= APPROVALS_NEEDED
        if just_ready:
            item["status"] = "ready_to_finalize"
            item["history"].append({"at": now, "by": info["name"], "action": "ready_to_finalize"})
        reopened = item["status"] == "ready_to_finalize" and _approve_count(item) < APPROVALS_NEEDED
        if reopened:
            item["status"] = "balloting"
            item["history"].append({"at": now, "by": info["name"], "action": "ballot_reopened"})
        item["updated_at"] = now
        _save_store(store)
    log_write(info, f"PUT trade-requests/{request_id}/ballot — {body.decision}")
    view = _public_view(item, info)
    if just_ready:
        trc_notify.notify_ready_to_finalize(view, APPROVALS_NEEDED)
        who = "a committee member" if view["head_approved"] else "the committee head"
        _tell_parties(item, f"The TRC approved the {trc_notify.trade_name(item)}. "
                            f"It goes through once {who} finalizes it.")
    if reopened:
        _tell_parties(item, f"A TRC vote on the {trc_notify.trade_name(item)} changed, so it no longer has "
                            f"{APPROVALS_NEEDED} approvals. It's back with the TRC for a vote.")
    return view


@router.post("/api/trade-requests/{request_id}/reject")
def reject_trade_request(request_id: str, body: RejectBody, info: dict = Depends(require_role("trc_head"))):
    now = _now()
    with _locked():
        store = _load_store()
        item = store["items"][_find(store, request_id, info)]
        _refuse_if_terminal(item)
        # Only a head who is also in one of its teams can get here before then.
        if _agreed_at(item) is None:
            raise HTTPException(status_code=409, detail="The teams haven't agreed to this yet, so it isn't with the TRC")
        item["status"] = "rejected"
        item["rejected"] = {"at": now, "by": info["name"], "reason": body.reason}
        item["history"].append({"at": now, "by": info["name"], "action": "rejected", "reason": body.reason})
        item["updated_at"] = now
        _save_store(store)
        closed = ent.trade_closed(item, info, f"The TRC rejected the trade it depends on. Reason: {body.reason}")
    log_write(info, f"POST trade-requests/{request_id}/reject")
    _tell_parties(item, f"The TRC rejected the {trc_notify.trade_name(item)}. Reason: {body.reason}")
    ent.announce_trade_closed(closed)
    return _public_view(item, info)


@router.post("/api/trade-requests/{request_id}/finalize")
def finalize_trade_request(request_id: str, body: FinalizeBody = FinalizeBody(),
                            info: dict = Depends(require_role("trc"))):
    with _locked():
        store = _load_store()
        item = store["items"][_find(store, request_id, info)]
        _refuse_if_terminal(item)
        # Counted again here: requests saved before the vote could reopen may
        # say ready with too few approvals.
        if item["status"] != "ready_to_finalize" or _approve_count(item) < APPROVALS_NEEDED:
            raise HTTPException(
                status_code=422,
                detail=f"Request has {_approve_count(item)} approvals, needs {APPROVALS_NEEDED} first")
        if not _is_head(info):
            if not _head_approved(item):
                raise HTTPException(
                    status_code=403,
                    detail="A TRC head has to finalize this one, because no head is among its approvals")
            if body.force:
                raise HTTPException(status_code=403, detail="Only a TRC head can override a failed check")

        extension = ent.ready_to_write(item)
        live = _live_check(item)
        # Ownership problems ("this asset isn't here anymore") are never
        # forceable, regardless of body.force: apply_trade has no ownership
        # check of its own (see _live_check's docstring — _validate_trade
        # never looks at current ownership), so forcing past a stale asset
        # would let the trade execute against a pick/player it no longer
        # actually controls, corrupting the conveyance tree rather than just
        # breaking a league rule the office might reasonably waive.
        if live["ownership_problems"]:
            raise HTTPException(status_code=422, detail={
                "message": "One or more assets in this trade are no longer where it expects them to be",
                "ownership_problems": live["ownership_problems"],
            })
        if live["release_problems"]:
            raise HTTPException(status_code=422, detail={
                "message": "One or more of this trade's releases can't happen",
                "release_problems": live["release_problems"],
            })
        if extension and not live["extension"]["legal"]:
            raise HTTPException(status_code=422, detail={
                "message": "The extension this trade depends on no longer passes its checks",
                "checks": live["extension"]["checks"],
                "can_force": False,
            })
        if not live["legal"] and not body.force:
            raise HTTPException(status_code=422, detail={
                "message": "Trade is no longer legal to execute",
                "checks": live["checks"],
                "can_force": _is_head(info),
            })
        if body.force and not (body.override_reason or "").strip():
            raise HTTPException(status_code=400, detail="override_reason is required to force a finalize.")

        # Numbered before applying, so the ledger entry carries the same
        # "Trade 52" as #transactions. Nothing is saved until the apply
        # succeeds, so a failed apply doesn't use up a number.
        league_year = season_clock.current_season()
        numbers = store.setdefault("trade_numbers", {})
        trade_number = numbers.get(league_year, _TRADE_NUMBER_SEED.get(league_year, 0)) + 1

        description = f"Trade {trade_number}"
        if body.force:
            description += f" (forced through — illegal per checks — override: {body.override_reason})"

        trade_in = TradeIn(**item["trade"])
        # Not relayed into #roster-log from here: the #transactions post below
        # is, and relaying both would put the trade in #roster-log twice.
        txn = apply_trade(
            trade_in, league_today_str(), info,
            description=description, force=body.force,
            # Same rule as _live_check's `legal`: only an error blocks. The
            # committee voted with the warnings in front of it.
            force_warnings_only=True, agreed_date=_agreed_date(item),
            **({"extension": poext._extension_details(extension)} if extension else {}))

        numbers[league_year] = trade_number

        now = _now()
        item["status"] = "finalized"
        item["finalized"] = {"at": now, "by": info["name"], "txn_id": txn["id"],
                             "league_year": league_year, "trade_number": trade_number}
        finalize_history = {"at": now, "by": info["name"], "action": "finalized", "txn_id": txn["id"]}
        if body.force:
            finalize_history["override_reason"] = body.override_reason
        item["history"].append(finalize_history)
        if extension:
            item["finalized"]["extension_txn_id"] = txn["extension_txn_id"]
        item["updated_at"] = now
        _save_store(store)
        if extension:
            ent.written(extension, txn["extension_txn_id"])
    log_write(info, f"POST trade-requests/{request_id}/finalize — txn {txn['id']}")
    trade_votes.post_trade(item, trade_number, txn["id"])
    _tell_parties(item, f"The {trc_notify.trade_name(item)} is done. It's Trade {trade_number}.")
    if extension:
        ent.announce_written(extension, item)
    return _public_view(item, info)
