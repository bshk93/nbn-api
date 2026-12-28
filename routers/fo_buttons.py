"""Clicks on the buttons under a front office notification.

`custom_id` is `fo:{action}:{TEAM}:{trade id or player}`, with `:{version}` after
a trade id once its terms have changed. Being in the
thread is not permission: the clicker's Discord must be linked to a member who
holds that team's role. Even then the click acts **for that one team only**, so
someone in two front offices, or an admin, can't consent for a team whose
thread they didn't click in.
"""
from __future__ import annotations

from fastapi import HTTPException

from .constants import VALID_TEAMS, logger
from .trc_discord import _member, _reply

UPDATE_MESSAGE = 7
NOT_LINKED = "Your Discord account isn't linked to an NBN member yet — run `/link` first."


def _update(payload: dict, note: str, acted: set[str]) -> dict:
    """The same message with what happened added and the used buttons gone."""
    message = payload.get("message") or {}
    embeds = [dict(e) for e in message.get("embeds") or [{}]]
    embeds[0]["description"] = ((embeds[0].get("description") or "") + f"\n\n**{note}**")[-4000:]
    rows = []
    for row in message.get("components") or []:
        kept = [b for b in row.get("components") or [] if b.get("custom_id") not in acted]
        if kept:
            rows.append({"type": 1, "components": kept})
    return {"type": UPDATE_MESSAGE,
            "data": {"embeds": embeds, "components": rows, "allowed_mentions": {"parse": []}}}


def handle(payload: dict) -> dict:
    custom_id = (payload.get("data") or {}).get("custom_id", "")
    parts = custom_id.split(":", 3)
    if len(parts) != 4 or parts[1] not in _ACTIONS or parts[2] not in VALID_TEAMS:
        return _reply("That button isn't something I recognize.")
    _, action, team, target = parts
    name, member = _member(payload)
    if not name:
        return _reply(NOT_LINKED)
    if team.lower() not in member["roles"]:
        return _reply(f"Only {team}'s front office can use this button.")
    info = {"name": name, "roles": [team.lower()]}
    try:
        return _ACTIONS[action](payload, info, team, target)
    except HTTPException as exc:
        return _reply(f"That didn't go through: {exc.detail}")
    except Exception:
        logger.exception("fo_buttons: %s failed", custom_id)
        return _reply("Something went wrong. Nothing may have changed; check it on nbn.today.")


def _trade(request_id: str) -> dict:
    from . import trade_requests as tr
    store = tr._load_store()
    return store["items"][tr._find(store, request_id)]


def _trade_ids(team: str, target: str) -> set[str]:
    return {f"fo:{a}:{team}:{target}" for a in ("consent", "decline")}


OLD_TERMS = ("The terms have changed since this message, so its buttons no longer work. "
             "Use the newer message or the trade's page.")


def _consent(payload: dict, info: dict, team: str, target: str) -> dict:
    from . import trade_requests as tr
    request_id, _, seen = target.partition(":")
    item, ids = _trade(request_id), _trade_ids(team, target)
    if int(seen or 1) != tr.version(item):
        return _update(payload, OLD_TERMS, ids)
    mine = (item.get("consents") or {}).get(team) or {}
    if mine.get("consented"):
        return _update(payload, f"{mine.get('by')} already gave {team}'s consent.", ids)
    if item["status"] != "awaiting_consent":
        return _update(payload, "This trade is no longer waiting for consent.", ids)
    tr.consent_trade_request(request_id, info, version=int(seen or 1))
    return _update(payload, f"{info['name']} gave {team}'s consent.", ids)


def _decline(payload: dict, info: dict, team: str, target: str) -> dict:
    from . import trade_requests as tr
    request_id, _, seen = target.partition(":")
    item, ids = _trade(request_id), _trade_ids(team, target)
    if int(seen or 1) != tr.version(item):
        return _update(payload, OLD_TERMS, ids)
    if item["status"] != "awaiting_consent":
        return _update(payload, "This trade is no longer waiting for consent, so it can't be declined here. "
                                "Use the trade's page.", ids)
    tr.withdraw_trade_request(request_id, tr.WithdrawBody(reason="Declined from Discord"), info)
    return _update(payload, f"{info['name']} declined for {team}. The trade is withdrawn.", ids)


def _block(fn_name: str):
    def act(payload: dict, info: dict, team: str, player: str) -> dict:
        from . import roster_picks as rp
        said = getattr(rp, fn_name)(info, {"team": team, "player": player})
        return _update(payload, f"{info['name']}: {said}.",
                       {f"fo:{a}:{team}:{player}" for a in ("block_remove", "block_keep")})
    return act


_ACTIONS = {
    "consent": _consent,
    "decline": _decline,
    "block_remove": _block("_inbox_remove_from_block"),
    "block_keep": _block("_inbox_snooze_block_player"),
}
