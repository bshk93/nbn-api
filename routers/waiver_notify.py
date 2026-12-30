"""§ 5.1 waiver wire Discord feeds — design record: nbn-today/docs/waiver-wire-spec.md § 6.

Each event posts to exactly one channel — a transaction never sends more than
a single Discord message:

* **`#waivers`** (own channel, `DISCORD_WAIVERS_CHANNEL`) — a release opening
  a 48-hour claim window. Reuses a channel that already exists and is already
  relayed into `#roster-log` by `roster_log_relay.py`'s `"waivers"` source
  (`humans_only: False`) — that machinery predates this module, built only
  because a human used to type these announcements in by hand. No relay
  changes needed; posting here programmatically *is* the whole "propagate in
  the discord" requirement. (Previously *also* posted to `fa-news` for the
  same event — a second, near-duplicate message — removed 2026-08-12.)
* **`fa-news`** (public, shared with `fa_notify.py`) — window closes only.
  Reuses `fa_notify._news`, whose signature (a slug + a finished string, never
  a team, never an offer object) is what stops a team name or a dollar figure
  reaching the public channel; nothing here tries to hand it either.
* **`pdc-alerts`** (private committee channel, shared with `fa_notify.py`) —
  every claim submitted, and the § 5 step 5 manual-tie flag. Claims are sealed
  everywhere else (spec § 2) — this is the only place any claim becomes
  visible before resolution, including to the committee.

Inert without its own env var, like every other Discord module here. Never
raises — a Discord outage must not fail or delay a real transaction, the same
guarantee `discord_notify`/`fa_notify` already give.
"""
import logging
import os
from typing import Optional

from . import discord_transport as transport
from . import fa_notify

logger = logging.getLogger("nbn-api")

DISCORD_WAIVERS_CHANNEL = os.environ.get("DISCORD_WAIVERS_CHANNEL", "").strip()

# Sized like fa_notify's own pdc-alerts feed (offer submissions) — a waiver
# claim is that order of event frequency, not the high-volume #transactions
# firehose discord_notify.py paces separately.
WAIVERS_MAX_BURST = 60
WAIVERS_BURST_WINDOW = 900


def _waivers_post(payload) -> bool:
    if not transport.configured(DISCORD_WAIVERS_CHANNEL):
        return False
    try:
        return transport.send(DISCORD_WAIVERS_CHANNEL, payload,
                              max_burst=WAIVERS_MAX_BURST, burst_window=WAIVERS_BURST_WINDOW)
    except Exception as exc:
        logger.warning("waivers channel post failed: %s", exc)
        return False


def _claims_close(waived_at: Optional[str]) -> Optional[str]:
    from .waivers import _waiver_deadline      # at call time: waivers imports this module
    deadline = _waiver_deadline({"created_at": waived_at})
    return deadline.isoformat() if deadline else None


def notify_waived(player_slug: str, team: str, waived_at: Optional[str] = None) -> None:
    """#waivers only (roster-log-relayed). A transaction posts to exactly one
    Discord channel; fa-news previously got a second, near-duplicate post for
    the same event, which is what this was fixed away from 2026-08-12.

    A card like the FFA clock's. The relay turns it back into text, so the title
    has to say the whole move: that is the line #roster-log reads.
    `waived_at` is the release's `created_at`, which the window runs from."""
    def build():
        closes = _claims_close(waived_at)
        return {
            "embeds": [fa_notify.news_card(
                player_slug, "Waiver claims are open for 48 hours.",
                f"📋 {fa_notify._name(player_slug)}: waived by {team}",
                fa_notify.COLOR_CLOCK_OPEN,
                [("Claims close", fa_notify._deadline(closes))] if closes else None)],
            "components": fa_notify.link_button(
                "Make a claim", f"{fa_notify.SITE}/free-agency/?claim={player_slug}"),
        }
    _waivers_post(build)


def notify_window_closed(player_slug: str, claimed: bool, claimed_by: Optional[str] = None) -> None:
    """fa-news, posted either way (spec § 6). Names the winning team: claims
    are sealed only while the window is open, and by now he is on that team's
    roster. Losing claimants are never named. The roster move itself goes to
    #roster-log through `discord_notify` (see `waivers._fire_waiver_notification`)."""
    name = fa_notify._name(player_slug)
    if claimed:
        text = f"Claimed by {f'**{claimed_by}**' if claimed_by else 'a team'}."
    else:
        text = "No further claims are being accepted."
    fa_notify._news(player_slug, text, title=f"🔒 {name}: waiver claims closed",
                    color=fa_notify.COLOR_CLOCK_CLOSED)


def notify_claim_submitted(player_slug: str, team: str, signing_method: Optional[str]) -> None:
    """pdc-alerts. The only place any claim is visible before resolution."""
    name = fa_notify._name(player_slug)
    method = f" (funded via {signing_method})" if signing_method else ""
    fa_notify._alert(lambda: {
        "content": f"**{team}** filed a waiver claim on **{name}**{method}.",
    })


def notify_manual_tie(player_slug: str, tied_teams: list[str], h2h: Optional[dict], season: Optional[str]) -> None:
    """pdc-alerts. Spec § 5 step 5 — a head-to-head tie that's itself tied (or
    a 3+-way tie) doesn't auto-resolve; this is the flag that tells PDC it's
    waiting on `POST /api/waivers/{txn_id}/resolve`."""
    name = fa_notify._name(player_slug)
    teams_str = " vs. ".join(tied_teams)
    h2h_str = ", ".join(f"{t} {w}" for t, w in h2h.items()) if h2h else "no head-to-head meetings this season"
    fa_notify._alert(lambda: {
        "content": (f"**{name}**'s waiver priority is tied between {teams_str} ({season}: {h2h_str}) "
                    f"and needs a PDC ruling — resolve it from the waivers panel."),
    })
