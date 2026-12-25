"""Discord announcements for the PDC extension pipeline (§ 6.2/6.3).

Three channels, two different appetites:

* **`pdc-alerts`** (`DISCORD_PDC_CHANNEL`) — private, committee-only, full
  detail. Reuses the **same** channel free agency already posts to rather
  than adding a second env var — per
  nbn-today/docs/poext-extension-pipeline.md D12, that channel is the shared
  committee alert feed, extensions included, not an FA-only one. Gets
  submitted/remanded/voided/restored/finalized — everything.
* **`fa-news`** (`DISCORD_FA_NEWS_CHANNEL`) and **`#roster-log`**
  (`DISCORD_ROSTER_LOG_CHANNEL`) — public, and **`agreed`-only** (D9: "public
  gets accept only"). A submitted, remanded or rejected proposal never
  reaches either — only the committee's final yes. `#roster-log` gets the
  full picture (team, contract shorthand — that channel already carries this
  much detail for every real transaction); `fa-news` gets the agreed deal
  too, team and contract (2026-10-19 — free agency hides those because bids
  are secret; an agreed extension is a decided contract). It goes through
  this module's own choke point below (`_news()`) rather than importing
  fa_notify's — the "one function can reach the public channel" discipline
  has to be a property of *this* module too, not borrowed from a different
  one that happens to write to the same host.

Same no-op-without-config rule as fa_notify/discord_notify: each channel is
independently inert without its own env var. Delivery is discord_transport's
shared paced queue — pdc-alerts' burst budget is split with fa_notify's own
PDC_MAX_BURST so the two can't collectively exceed what one channel can take
(see POEXT_MAX_BURST below); fa-news is its own budget, split the same way
against fa_notify's NEWS_MAX_BURST.

Every function here is best-effort and never raises: the proposal, remand or
finalize it describes has already been written, and Discord must not be able
to fail it.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

from . import discord_transport as transport
from .discord_notify import (SITE, _contract_breakdown, _contract_str, _player_name,
                             with_team_pings)
from .fa_notify import _promises_str
from .players import load_player_bios
from .constants import VALID_TEAMS

logger = logging.getLogger(__name__)

DISCORD_PDC_CHANNEL = os.environ.get("DISCORD_PDC_CHANNEL", "").strip()
# Deliberately the same env var fa_notify.py reads — one public news feed,
# not a second channel for extensions to announce into.
DISCORD_FA_NEWS_CHANNEL = os.environ.get("DISCORD_FA_NEWS_CHANNEL", "").strip()

PDC_SITE = "https://pdc.nbn.today"

# Half of fa_notify's PDC_MAX_BURST (120/900s) — the two modules share one
# channel and must not collectively exceed what it can take. Extensions are
# far lower-volume than free agency (~32 real eligible players vs hundreds of
# free agents), so 60 clears any plausible extension-specific burst with room
# to spare; if that ever proves wrong, tests/test_poext_notify.py is the
# place to size it against real measured volume, the way fa_notify's own
# figure was.
POEXT_MAX_BURST = 60
POEXT_BURST_WINDOW = 900

# fa-news half: same reasoning as POEXT_MAX_BURST above, against fa_notify's
# NEWS_MAX_BURST (60/900s) rather than PDC_MAX_BURST — this only ever posts
# on `agreed`, so real volume is a fraction of the ~32-player eligible pool,
# not every proposal event.
NEWS_MAX_BURST = 30
NEWS_BURST_WINDOW = 900

COLOR_SUBMIT = 0x60A5FA
COLOR_REMAND = 0xFB923C
COLOR_VOID = 0xEF4444
COLOR_RESTORE = 0x60A5FA
COLOR_AGREED = 0x22C55E
COLOR_REJECTED = 0xEF4444

KIND_LABELS = {"veteran": "Veteran", "rookie_scale": "Rookie scale", "extend_and_trade": "Extend-and-trade"}


def _name(slug: str) -> str:
    try:
        return _player_name(slug, load_player_bios()) or slug
    except Exception:
        return slug


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _link(slug: str) -> str:
    return f"{PDC_SITE}/#/p/{slug}"


def _alert(embed_fn) -> bool:
    """Post to the shared private committee channel. Never raises."""
    try:
        return transport.send(DISCORD_PDC_CHANNEL, embed_fn,
                              max_burst=POEXT_MAX_BURST, burst_window=POEXT_BURST_WINDOW)
    except Exception as exc:
        logger.warning("PO-EXT alert failed: %s", exc)
        return False


_TEAM_ABBRS = sorted(VALID_TEAMS)
_ABBR_RE = re.compile(r"\b(" + "|".join(_TEAM_ABBRS) + r")\b")


def _news(slug: str, text: str, *, ping: Optional[str] = None) -> bool:
    """Post to the **public** `fa-news` channel, pinging `ping`'s team role.

    The only function in this module that can reach it. It takes a finished
    string, never a proposal, so only the agreed path decides what goes
    public. Since 2026-10-19 that string names the team and contract; the
    team is pinged because it is waiting on the decision.
    """
    if not transport.configured(DISCORD_FA_NEWS_CHANNEL):
        return False
    try:
        return transport.send(DISCORD_FA_NEWS_CHANNEL, with_team_pings(text, [ping]),
                              max_burst=NEWS_MAX_BURST, burst_window=NEWS_BURST_WINDOW)
    except Exception as exc:
        logger.warning("PO-EXT news post failed for %s: %s", slug, exc)
        return False


def _proposal_fields(p: dict) -> list[dict]:
    slug, team = p["player"], p["team"]
    contract = p.get("contract") or {}
    fields = [
        {"name": "Player", "value": f"[{_name(slug)}]({SITE}/players/?p={slug})", "inline": True},
        {"name": "Team", "value": f"[{team}]({SITE}/teams/{team})", "inline": True},
        {"name": "Proposal", "value": f"#{p['number']} · v{p.get('version', 1)} · {KIND_LABELS.get(p.get('kind'), p.get('kind') or '—')}",
         "inline": True},
    ]
    breakdown = _contract_breakdown(contract)
    if breakdown:
        fields.append({"name": "Year by year", "value": breakdown, "inline": False})
    # pdc-alerts is private, so the pitch and promises belong here — and only
    # here: nothing below reaches fa-news.
    fields.append({"name": "Promises", "value": _promises_str(p.get("promises")), "inline": False})
    if p.get("pitch"):
        fields.append({"name": "Pitch", "value": _truncate(p["pitch"], 1000), "inline": False})
    return fields


def notify_proposal_submitted(p: dict) -> None:
    """A proposal reached the queue — the first submission or a resubmission
    after a remand (one endpoint, per D4, so one announcement path)."""
    revision = p.get("version", 1) > 1

    def build():
        return {"embeds": [{
            "title": f"{p['team']} — extension proposal for {_name(p['player'])}"
                    + (f" (v{p['version']})" if revision else ""),
            "description": f"{_contract_str(p.get('contract') or {})}"
                          + (" — resubmitted after a remand." if revision else " — submitted, unclaimed."),
            "color": COLOR_SUBMIT,
            "fields": _proposal_fields(p),
            "url": _link(p["player"]),
        }]}
    _alert(build)


def notify_proposal_remanded(p: dict, remand: dict) -> None:
    def build():
        return {"embeds": [{
            "title": f"{_name(p['player'])} — extension proposal sent back",
            "description": f"**{remand['by']}**: {_truncate(remand.get('note'), 1500)}",
            "color": COLOR_REMAND,
            "fields": [{"name": "Proposal", "value": f"#{p['number']} · v{remand.get('from_version', p.get('version', 1))}", "inline": True},
                      {"name": "Team", "value": p["team"], "inline": True}],
            "url": _link(p["player"]),
        }]}
    _alert(build)


def notify_proposal_voided(p: dict) -> None:
    void = p.get("void") or {}
    def build():
        return {"embeds": [{
            "title": f"{p['team']} — extension proposal for {_name(p['player'])} voided",
            "description": _truncate(void.get("reason"), 1500) or "—",
            "color": COLOR_VOID,
            "fields": [{"name": "Proposal", "value": f"#{p['number']}", "inline": True},
                      {"name": "By", "value": void.get("by") or "—", "inline": True}],
            "url": _link(p["player"]),
        }]}
    _alert(build)


def notify_proposal_restored(p: dict) -> None:
    def build():
        return {"embeds": [{
            "title": f"{p['team']} — extension proposal for {_name(p['player'])} restored",
            "description": f"Back to **{p['status']}** — live again.",
            "color": COLOR_RESTORE,
            "fields": [{"name": "Proposal", "value": f"#{p['number']}", "inline": True}],
            "url": _link(p["player"]),
        }]}
    _alert(build)


def notify_player_finalized(slug: str, proposal: dict, final: dict) -> None:
    """The committee's decision — always to `pdc-alerts`; on `agreed` only,
    also to the public `fa-news` channel (D9: "public gets accept only"). A
    submitted, remanded or rejected proposal never reaches it — only the yes.
    `#roster-log` gets the agreed extension too, but not from here: finalize
    now writes a real transaction (`apply_extension`), whose own
    `notify_transaction` post to `#transactions` the roster-log-relay poller
    mirrors on its own (finalize passes `relay_to_roster_log=True` for that —
    without it the mirror skips the post) — this function no longer posts
    there directly.
    """
    team = proposal["team"]
    outcome = final["outcome"]
    color = COLOR_AGREED if outcome == "agreed" else COLOR_REJECTED
    exhausted_note = ""
    if outcome == "rejected" and final.get("exhausted"):
        exhausted_note = "\n\n§ 6.3: three proposals now rejected — no further extension opportunities arise for this player unless PO-EXT unlocks it."

    def build():
        # The terms the committee just decided on — without them the post
        # said only who voted how, and the channel couldn't tell what passed.
        contract = proposal.get("contract") or {}
        terms = [{"name": "Contract",
                  "value": (_contract_str(contract) or "—")
                           + (f" · {KIND_LABELS.get(proposal.get('kind'), proposal.get('kind'))}"
                              if proposal.get("kind") else ""),
                  "inline": False}]
        breakdown = _contract_breakdown(contract)
        if breakdown:
            terms.append({"name": "Year by year", "value": breakdown, "inline": False})
        if proposal.get("eaps_assumption"):
            terms.append({"name": "EAPS assumption",
                          "value": f"Final salary {proposal['eaps_assumption']} EAPS (prices the trailing hold, § 3.10)",
                          "inline": False})
        embed = {
            "title": f"{_name(slug)} — extension {outcome}",
            "description": (f"{(final.get('totals') or {}).get('accept', 0)} accept – "
                            f"{(final.get('totals') or {}).get('reject', 0)} reject balls · "
                            + ("over 85%, decided by the ballot" if final.get("path") == "automatic"
                               else "decided by lottery draw")
                            + f" · locked by {final['locked_by']}" + exhausted_note),
            "color": color,
            "fields": [{"name": "Team", "value": team, "inline": True},
                       {"name": "Proposal", "value": f"#{proposal.get('number', '?')} · v{proposal.get('version', 1)}", "inline": True}]
                      # § 6.3's three-proposal limit is an expiring veteran's only.
                      + ([{"name": "Rejections this negotiation",
                           "value": str(final.get("rejections_total", 0)) + "/3", "inline": True}]
                         if final.get("rejection_limit") else [])
                      + terms,
            "url": _link(slug),
        }
        if outcome == "agreed":
            embed["footer"] = {"text": "Not written yet: it waits on its trade, which goes to the TRC next."
                               if final.get("awaiting_trade")
                               else f"Written to the ledger — txn {final.get('txn_id', '?')}."}
        return {"embeds": [embed]}
    _alert(build)

    # An extend-and-trade isn't public until its trade is done, when
    # extend_and_trade.py calls `announce_agreed`.
    if outcome == "agreed" and not final.get("awaiting_trade"):
        announce_agreed(slug, proposal)


def announce_agreed(slug: str, proposal: dict, to_team: Optional[str] = None) -> None:
    """The public `fa-news` line. `to_team` is where an extend-and-trade sent him."""

    # No direct #roster-log post here any more. finalize now calls
    # apply_extension for real (transactions.py), which already posts to
    # #transactions via notify_transaction — and the roster-log-relay poller
    # mirrors that into #roster-log on its own within 60s (discord-integrations.md
    # "The #roster-log mirror"), same as FA's finalize has always relied on for
    # an accepted offer. The direct post this module used to make here existed
    # specifically because finalize produced no real transaction for the poller
    # to find; positing one anyway once a real one exists would double the
    # channel up, worded as "pending" beside one that already happened.

    # fa-news: the agreed deal in full — team and contract. Free agency keeps
    # its public posts name-only because bids are secret; an agreed extension
    # is a decided contract, already public in #transactions, so there is
    # nothing to hide (decided 2026-10-19). What stays from fa_notify is the
    # boundary: only this accept path reaches the public channel.
    contract_line = _contract_str(proposal.get("contract") or {})
    _news(slug, f"✍️ **{_name(slug)}** has agreed to a contract extension with **{proposal['team']}**"
                + (f" and been traded to **{to_team}**" if to_team else "")
                + (f": {contract_line}." if contract_line else "."), ping=to_team or proposal["team"])
