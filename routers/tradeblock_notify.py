"""Optional per-edit Discord post for manual tradeblock changes.

`PUT /api/trading-block/{team}` is also how a player quietly falls off the
block for reasons that have nothing to do with anyone editing it — most
notably `_apply_trade`, which drops a dealt player from their old team's
block as part of applying the trade. Silently reposting a message every time
would announce noise, not moves, so this module is never called from a
transaction apply path. It is opt-in: `roster_picks.put_trading_block` posts
a save's diff only when the caller sends `notify_discord`, and
`announce_trading_block` posts what changed since a state the trade hub's desk
hands back, when the team presses its Post to Discord button.

Uses the same shared queue/pacing as `discord_notify` and `fa_notify`
(`discord_transport`), sized for how this channel actually gets used — a team
editing its own block by hand, not an automated feed. Set
`DISCORD_TRADEBLOCK_CHANNEL` to the target channel id; unset, this module is a
complete no-op.
"""
from __future__ import annotations

import os

from . import discord_transport as transport

DISCORD_TRADEBLOCK_CHANNEL = os.environ.get("DISCORD_TRADEBLOCK_CHANNEL", "").strip()

# A manual edit, not an automated feed — a handful of saves per team per day at
# most. Sized well above any plausible real burst while still catching a loop.
MAX_BURST = 30
BURST_WINDOW = 900   # seconds


def _pick_label(team: str, year, round_: str, orig: str) -> str:
    orig = (orig or "Own").strip()
    if orig == "Own" or orig.upper() == team.upper():
        return f"{year} {round_}"
    return f"{year} {round_} ({orig})"


# What the post says about a listed asset: the stance, then the team's note.
STANCE_LABEL = {"shopping": "Shopping", "listening": "Listening"}
NOTE_MAX = 200
CONTENT_MAX = 1900   # Discord's hard limit is 2,000


def _listing_line(label: str, entry: dict | None) -> str:
    entry = entry or {}
    stance = STANCE_LABEL.get(entry.get("stance"), "Listening")
    was = entry.get("was_stance")
    if was and was != (entry.get("stance") or "listening"):
        stance += f" (was {STANCE_LABEL.get(was, 'Listening')})"
    parts = [f"**{label}**", stance]
    note = " ".join(str(entry.get("notes") or "").split())
    if note:
        parts.append(f'"{note[:NOTE_MAX - 1] + "…" if len(note) > NOTE_MAX else note}"')
    return "• " + " · ".join(parts)


def notify_tradeblock_change(
    member: str,
    team: str,
    added_players: list[str],
    removed_players: list[str],
    added_picks: list[dict],
    removed_picks: list[dict],
    listed_players: list[dict] | None = None,
    changed_players: list[dict] | None = None,
    changed_picks: list[dict] | None = None,
) -> None:
    """Announce one team's manual tradeblock edit. Fire-and-forget — never
    raises, and the save it describes has already been written by the time
    this is called.

    Each added asset gets its own line with its stance (shopping or
    listening) and the team's note. A pick's stance and note ride on the pick
    dict; a player's come from `listed_players`, the stored block's player
    entries, matched by name. A listing whose stance or note changed gets the
    same line, with the stance it had before when that changed.
    """
    if not transport.configured(DISCORD_TRADEBLOCK_CHANNEL):
        return

    def label(p: dict) -> str:
        return _pick_label(team, p["year"], p["round"], p.get("team", ""))

    by_name = {e.get("player"): e for e in (listed_players or [])}
    added = [_listing_line(n, by_name.get(n)) for n in added_players]
    added += [_listing_line(label(p), p) for p in added_picks]
    changed = [_listing_line(e.get("player"), e) for e in (changed_players or [])]
    changed += [_listing_line(label(p), p) for p in (changed_picks or [])]
    removed = list(removed_players) + [label(p) for p in removed_picks]
    if not added and not changed and not removed:
        return

    who = f"**{member or 'Someone'}** ({team})"
    if not added and not changed:
        content = f"{who} removed {', '.join(removed)} from the tradeblock."
    else:
        if added:
            lines = [f"{who} added to the tradeblock:", *added]
            if changed:
                lines += ["And updated:", *changed]
        else:
            lines = [f"{who} updated the tradeblock:", *changed]
        if removed:
            lines.append(f"They also removed {', '.join(removed)}.")
        content = "\n".join(lines)
    if len(content) > CONTENT_MAX:
        content = content[:CONTENT_MAX - 1] + "…"
    transport.send(DISCORD_TRADEBLOCK_CHANNEL, {"content": content},
                    max_burst=MAX_BURST, burst_window=BURST_WINDOW)
