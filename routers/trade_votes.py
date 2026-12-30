"""Trade votes: the finalized-trade card in #transactions, and "Who won?".

`post_trade` runs once per trade, when the TRC finalizes it. It stores the
trade as it stood that day (ratings, contracts) with an empty ballot, then
posts the card with one button per team, Even, and a link to the site's page.

One vote per member, from Discord or nbn.today/trades/, into the same record.
Decided 2026-12-28:

* any member can vote, the teams in the trade included;
* voting closes 30 days after the trade (`VOTE_DAYS`; 7 until 2026-12-30), counted
  from `opened_at`, so a change to it covers trades already posted;
* Discord shows counts only; the site lists who voted for what.

Trades before the buttons carry the emoji reactions on their posts, brought in
once by `import_trade_votes.py` (`imported`, with `unlinked` counts).

Discord shows everyone the same card, so your own vote is shown in a private
reply (`_panel`) with your pick locked. Voting on the card opens it, and so does
the card's My vote button, which changes nothing.

Every vote, from Discord or the site, then edits the post through
`discord_transport.edit`, which needs the message id: it is saved when the post
is delivered, and again from any click on the card, in case a restart lost it.
Never from a click on the private reply, whose message id is its own.

Team logos are the server's own emojis, as the tradeblock board last found them;
a team without one shows as its abbreviation.

#roster-log copies the card (`roster_log_relay`) without the logos, bold, votes,
ratings or contracts: it keeps the fields named "XXX receives" / "XXX releases"
and drops the italic part of each line. So anything the committee must enter (a
pick's protection, the team it came from) goes in the plain part, never in
`detail`. The old team is named only when three or more teams are in the trade:
with two it can only be the other one.
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import season_clock

from . import discord_transport as transport
from . import tradeblock_board, trc_notify
from .auth import get_token_info
from .constants import DATA_DIR
from .discord_notify import SITE, TYPE_COLORS, _contract_str
from .players import load_ovr, load_player_bios
from .storage import _load_json, _save_json, log_write

logger = logging.getLogger(__name__)
router = APIRouter()

# Not trade-votes.json: that is an August 2026 tally of the same reactions, another shape.
TRADE_VOTES_FILE = DATA_DIR / "trade-ballots.json"  # {txn_id: record}
VOTE_DAYS = 30
EVEN = "even"
PREFIX = "trade_won"            # custom_id: trade_won:{choice}:{txn_id}, plus :me on the private reply
MINE = "mine"                   # the My vote button, in place of a choice
UPDATE_MESSAGE = 7
BAR_CELLS = 10
FIELD_LIMIT = 1024              # Discord's ceiling on one embed field

_lock = threading.Lock()


def _load() -> dict:
    return _load_json(TRADE_VOTES_FILE, {})


def _save(store: dict) -> None:
    _save_json(TRADE_VOTES_FILE, store)


# ── the trade, as it stood when it was made ───────────────────────────────────

def _detail(slug: str, bios: dict, ovrs: dict, season: str) -> str:
    """"86 OVR · 1 yr · $57.2M": what is left on the deal from this season."""
    bio = bios.get(slug) or {}
    history = ovrs.get(slug) or []
    bits = [f"{history[-1]['ovr']} OVR"] if history else []
    if bio.get("type") == "draft-rights":
        bits.append("draft rights")
    else:
        contract = _contract_str({
            "type": bio.get("type"),
            "salaries": {y: v for y, v in (bio.get("salaries") or {}).items() if y >= season},
            "cap_holds": {y: v for y, v in (bio.get("cap_holds") or {}).items() if y >= season},
        })
        if contract:
            bits.append(contract)
    return " · ".join(bits)


def _asset(a: dict, bios: dict, ovrs: dict, season: str) -> dict:
    if a.get("type") == "player":
        return {"slug": a["slug"], "name": trc_notify._trade_asset(a, bios),
                "detail": _detail(a["slug"], bios, ovrs, season)}
    return {"name": trc_notify._trade_asset(a, bios)}


def _order(a: dict, ovrs: dict) -> tuple:
    """Players first, best rating on top, then picks by year and round."""
    if a.get("type") == "player":
        history = ovrs.get(a["slug"]) or []
        return (0, -history[-1]["ovr"] if history else 0, 0)
    return (1, a.get("year") or 0, a.get("round") or 0)


def _sides(item: dict) -> list[dict]:
    bios, ovrs, season = load_player_bios(), load_ovr(), season_clock.current_season()
    raw: dict[str, list[tuple[dict, str]]] = {}
    for tr in (item.get("trade") or {}).get("transfers", []):
        raw.setdefault(tr["to_team"], []).extend((a, tr["from_team"]) for a in tr.get("assets", []))
    received = {team: [{**_asset(a, bios, ovrs, season), "from": frm}
                       for a, frm in sorted(got, key=lambda x: _order(x[0], ovrs))]
                for team, got in raw.items()}
    releases = trc_notify._releases(item)
    teams = list(dict.fromkeys([*received, *(item.get("parties") or [])]))
    return [{"team": t, "receives": received.get(t, []),
             "releases": [{"slug": s, "name": trc_notify._player_name(s, bios) or s}
                          for s in sorted(releases.get(t, []),
                                          key=lambda s: _order({"type": "player", "slug": s}, ovrs))]}
            for t in teams]


def _teams(rec: dict) -> list[str]:
    return [s["team"] for s in rec["sides"]]


def _counts(rec: dict) -> dict[str, int]:
    counts = {c: 0 for c in [*_teams(rec), EVEN]}
    for v in rec["votes"].values():
        counts[v["choice"]] = counts.get(v["choice"], 0) + 1
    # Imported reactions from people with no linked account (import_trade_votes.py).
    for choice, n in (rec.get("unlinked") or {}).items():
        counts[choice] = counts.get(choice, 0) + n
    return counts


def _closes(rec: dict) -> datetime:
    # Older records also hold a `closes_at` from the 7-day limit. It is not read.
    return datetime.fromisoformat(rec["opened_at"]) + timedelta(days=VOTE_DAYS)


def is_open(rec: dict) -> bool:
    return datetime.now(timezone.utc) < _closes(rec)


# ── the Discord card ──────────────────────────────────────────────────────────

def _fields(name: str, lines: list[str]) -> list[dict]:
    """One field, or several when the lines run past Discord's field limit."""
    chunks: list[str] = []
    for line in lines:
        if chunks and len(chunks[-1]) + 1 + len(line) <= FIELD_LIMIT:
            chunks[-1] += "\n" + line
        else:
            chunks.append(line)
    return [{"name": name if i == 0 else f"{name} (cont.)", "value": c, "inline": False}
            for i, c in enumerate(chunks)]


def _label(a: dict) -> str:
    """Players in bold, picks plain. Only a player has a slug."""
    return f"**{a['name']}**" if a.get("slug") else a["name"]


def _bars(counts: dict[str, int], logos: dict[str, str]) -> str:
    """One line per choice: logo, bar, votes and share. Any vote fills a cell."""
    total = sum(counts.values())
    lines = []
    for c, n in counts.items():
        filled = max(1, round(BAR_CELLS * n / total)) if n else 0
        mark = "⚖️" if c == EVEN else logos.get(c) or f"**{c}**"
        lines.append(f"{mark} {'🟦' * filled}{'⬜' * (BAR_CELLS - filled)} **{n}**"
                     + (f" · {round(100 * n / total)}%" if total else ""))
    return "\n".join(lines)


def _button_emoji(choice: str, logos: dict[str, str]) -> dict:
    """A button takes its emoji as an object, not as the text tag."""
    if choice == EVEN:
        return {"emoji": {"name": "⚖️"}}
    m = re.fullmatch(r"<(a?):(\w+):(\d+)>", logos.get(choice) or "")
    return {"emoji": {"name": m[2], "id": m[3], "animated": bool(m[1])}} if m else {}


def _choice_button(choice: str, txn_id: str, logos: dict[str, str]) -> dict:
    return {"type": 2, "style": 2, "label": "Even" if choice == EVEN else choice, **_button_emoji(choice, logos),
            "custom_id": f"{PREFIX}:{choice}:{txn_id}"}


def _rows(buttons: list[dict]) -> list[dict]:
    """Five buttons to a row is Discord's limit; a big trade needs two."""
    return [{"type": 1, "components": buttons[i:i + 5]} for i in range(0, len(buttons), 5)]


def card(rec: dict) -> dict:
    """The whole message: embed and buttons. Buttons go once voting closes."""
    logos = tradeblock_board.saved_logos()
    named = {t: f"{logos[t]} {t}" if logos.get(t) else t for t in _teams(rec)}
    show_from = len(rec["sides"]) > 2       # with two teams it can only be the other one
    fields = []
    for s in rec["sides"]:
        fields += _fields(f"{named[s['team']]} receives", [
            _label(a) + (f" ({a['from']})" if show_from else "") + (f" · *{a['detail']}*" if a.get("detail") else "") for a in s["receives"]])
    for s in rec["sides"]:
        fields += _fields(f"{named[s['team']]} releases", [_label(a) for a in s["releases"]])
    counts = _counts(rec)
    total = sum(counts.values())
    open_ = is_open(rec)
    fields.append({"name": f"Who won? · {total} vote{'' if total == 1 else 's'}", "inline": False,
                   "value": f"{_bars(counts, logos)}\n" + (
                       f"Voting ends <t:{int(_closes(rec).timestamp())}:D>" if open_ else "Voting has closed")})
    buttons = [*(_choice_button(c, rec["txn_id"], logos) for c in [*_teams(rec), EVEN]),
               {"type": 2, "style": 2, "label": "My vote",
                "custom_id": f"{PREFIX}:{MINE}:{rec['txn_id']}"}] if open_ else []
    url = f"{SITE}/trades/?id={rec['txn_id']}"
    buttons.append({"type": 2, "style": 5, "label": "View trade", "url": url})
    return {
        "embeds": [{"title": f"Trade {rec['number']} · {' ⇄ '.join(named.values())}",
                    "color": TYPE_COLORS["trade"], "url": url, "fields": fields}],
        "components": _rows(buttons),
    }


def _panel(rec: dict, member: str, before: Optional[str] = None) -> dict:
    """The private reply: this member's vote, their pick locked, the rest to
    switch to. `before` is the choice a click just replaced."""
    logos = tradeblock_board.saved_logos()

    def named(c: str) -> str:
        return "⚖️ **Even**" if c == EVEN else f"{logos[c]} **{c}**" if logos.get(c) else f"**{c}**"
    mine = (rec["votes"].get(member) or {}).get("choice")
    trade, open_ = f"Trade {rec['number']}", is_open(rec)
    if not mine:
        text = f"You haven't voted on {trade} yet. Who won?" if open_ else f"You didn't vote on {trade}."
    elif before and before != mine:
        text = f"You changed your vote on {trade} from {named(before)} to {named(mine)}."
    else:
        text = f"You voted {named(mine)} on {trade}."
    if not open_:
        text += " Voting has closed."
    elif mine:
        text += f" You can change it until <t:{int(_closes(rec).timestamp())}:D>."
    buttons = []
    for c in [*_teams(rec), EVEN] if open_ else []:
        b = _choice_button(c, rec["txn_id"], logos)
        b["custom_id"] += ":me"
        if c == mine:
            b |= {"style": 3, "disabled": True, "emoji": {"name": "✅"}}
        buttons.append(b)
    return {"content": text, "components": _rows(buttons), "flags": 1 << 6}


def _remember_message(txn_id: str, message: dict) -> None:
    mid, channel = str(message.get("id") or ""), str(message.get("channel_id") or "")
    if not mid or not channel:
        return
    with _lock:
        store = _load()
        rec = store.get(txn_id)
        if rec and rec.get("message") != {"id": mid, "channel": channel}:
            rec["message"] = {"id": mid, "channel": channel}
            _save(store)


def post_trade(item: dict, number: int, txn_id: str) -> bool:
    """Open the vote and post the card to #transactions. Never raises: the
    trade is already written."""
    try:
        now = datetime.now(timezone.utc)
        rec = {"txn_id": txn_id, "number": number,
               "league_year": (item.get("finalized") or {}).get("league_year"),
               "sides": _sides(item), "votes": {},
               "opened_at": now.isoformat(timespec="seconds")}
        with _lock:
            store = _load()
            store[txn_id] = rec
            _save(store)
        return transport.send(trc_notify.DISCORD_TRADES_CHANNEL, lambda: card(rec),
                              max_burst=trc_notify.TRC_MAX_BURST,
                              burst_window=trc_notify.TRC_BURST_WINDOW,
                              on_sent=lambda message: _remember_message(txn_id, message))
    except Exception:
        logger.exception("#transactions trade post failed")
        return False


# ── voting ────────────────────────────────────────────────────────────────────

def _vote(txn_id: str, choice: str, member: str, via: str) -> tuple[dict, Optional[str]]:
    """Record a vote. Returns the record and the member's earlier choice."""
    with _lock:
        store = _load()
        rec = store.get(txn_id)
        if not rec:
            raise HTTPException(404, "There's no vote on this trade.")
        if not is_open(rec):
            raise HTTPException(409, "Voting on this trade has closed.")
        if choice not in _counts(rec):
            raise HTTPException(422, "That isn't one of the choices.")
        before = (rec["votes"].get(member) or {}).get("choice")
        if before != choice:
            rec["votes"][member] = {"choice": choice, "via": via,
                                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            _save(store)
    return rec, before


def _redraw(rec: dict) -> None:
    """Edit the #transactions post to match the record."""
    message = rec.get("message")
    if message:
        transport.edit(message["channel"], message["id"], card(rec))


def _reply(text: str) -> dict:
    return {"type": 4, "data": {"content": text, "flags": 1 << 6}}


def handle_component(payload: dict) -> dict:
    """A click on the card or on the private reply it opened. Answers privately
    with the member's vote; the card's new count follows as an edit."""
    from .trc_discord import _member
    parts = str((payload.get("data") or {}).get("custom_id", "")).split(":")
    private = parts[3:] == ["me"]
    if parts[0] != PREFIX or len(parts) != (4 if private else 3):
        return _reply("Unsupported button.")
    choice, txn_id = parts[1:3]
    name, _info = _member(payload)
    if not name:
        return _reply("Your Discord account isn't linked to an NBN member yet — run `/link` first.")
    if not private and txn_id in _load():
        _remember_message(txn_id, payload.get("message") or {})
    before = None
    if choice == MINE:
        rec = _load().get(txn_id)
        if not rec:
            return _reply("There's no vote on this trade.")
        redraw = not is_open(rec)
    else:
        try:
            rec, before = _vote(txn_id, choice, name, "discord")
        except HTTPException as exc:
            if exc.status_code != 409:
                return _reply(str(exc.detail))
            rec = _load()[txn_id]
        redraw = True
    if redraw:      # once voting has closed, this takes the buttons off
        _redraw(rec)
    return {"type": UPDATE_MESSAGE if private else 4, "data": _panel(rec, name, before)}


# ── the site ──────────────────────────────────────────────────────────────────

class VoteBody(BaseModel):
    choice: str


def _public(rec: dict) -> dict:
    return {**{k: rec.get(k) for k in ("txn_id", "number", "league_year", "sides", "opened_at")},
            "closes_at": _closes(rec).isoformat(timespec="seconds"),
            "open": is_open(rec), "counts": _counts(rec), "unlinked": rec.get("unlinked") or {},
            "imported": bool(rec.get("imported")),
            "votes": {name: v["choice"] for name, v in rec["votes"].items()}}


@router.get("/api/trade-votes")
def list_trade_votes():
    """Every trade with a vote, newest first."""
    return sorted((_public(r) for r in _load().values()), key=lambda r: r["opened_at"], reverse=True)


@router.put("/api/trade-votes/{txn_id}")
def put_trade_vote(txn_id: str, body: VoteBody, info: dict = Depends(get_token_info)):
    rec, _ = _vote(txn_id, body.choice, info["name"], "site")
    log_write(info, f"PUT trade-votes/{txn_id} — {body.choice}")
    _redraw(rec)
    return _public(rec)
