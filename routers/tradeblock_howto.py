"""The pinned how-to in the tradeblock channel.

Posted once and pinned, beside the live board. A change to the
wording below edits the same post. `step()` runs on the board's thread; once
the post is up and pinned it reads one small file and stops there.

`tradeblock-howto.json`: `{channel, id, hash, pinned, pin_tried}`. `id` is null
while a first post is being sent: found that way on a start, it may or may not
have gone out, so nothing is sent again. Delete the file to have it posted
afresh, which is also the way back after someone deletes the message.
"""
from __future__ import annotations

import time

from . import tradeblock_board as board
from .constants import DATA_DIR, logger
from .league_time import league_today_str
from .storage import _load_json, _save_json

HOWTO_FILE = DATA_DIR / "tradeblock-howto.json"
TITLE = "📌 How the tradeblock works"


def render() -> dict:
    from .tradeblock_alerts import MIN_OVR
    return {
        "embeds": [{"title": TITLE, "color": board.COLOR, "description": (
            "This channel runs off the site. Update your block there and it shows up here within a minute or two.\n\n"
            "**Update your block**\n"
            "- Tap **Update my block** below.\n"
            "- Mark each player **Shopping** or **Listening**, and add a note if you want.\n"
            "- Say if you're buying, retooling or selling, and what you want back.\n"
            "- Traded players and picks come off on their own.\n\n"
            "**What you'll see here**\n"
            "- **The live board:** one post that updates itself with top names, latest changes, and who's buying or selling. "
            "Pick a team from the dropdown to see its whole block.\n"
            f"- **Big names:** a player rated {MIN_OVR}+ gets his own post for 24 hours.\n\n"
            "**Keep it fresh**\n"
            "Players you haven't touched in over 2 weeks drop out of the top names. To bring one back, "
            "change his note or stance, or tap **Still available** when the site asks.")}],
        "components": [{"type": 1, "components": [
            {"type": 2, "style": 5, "label": label, "url": board.SITE + path} for label, path in (
                ("Update my block", "/trade/#desk"), ("Full market", "/trade/#market"),
                ("All rosters", "/teams/rosters/"))]}],
        "allowed_mentions": {"parse": []}}


def tick() -> None:
    from .fo_channels import DiscordError
    channel, body = board.DISCORD_TRADEBLOCK_CHANNEL, render()
    state = _load_json(HOWTO_FILE, None)
    if not state or state["channel"] != channel:
        old = state
        state = {"channel": channel, "id": None}
        _save_json(HOWTO_FILE, state)       # first, so a failed save can't post one a minute
        try:
            state["id"] = str(board._call("POST", f"/channels/{channel}/messages", body)["id"])
        except Exception:
            _save_json(HOWTO_FILE, old)
            raise
        state.update(hash=board._hash(body), pinned=False)
        _save_json(HOWTO_FILE, state)
    if not state["id"]:
        return
    if state["hash"] != board._hash(body):
        try:
            board._call("PATCH", f"/channels/{channel}/messages/{state['id']}", body)
        except DiscordError as exc:
            if exc.code != board.UNKNOWN_MESSAGE:
                raise                       # deleted by someone: leave it gone
        state["hash"] = board._hash(body)
        _save_json(HOWTO_FILE, state)
    today = league_today_str()
    if not state["pinned"] and state.get("pin_tried") != today:
        state["pin_tried"] = today          # once a day, until the bot is allowed to
        try:
            board._call("PUT", f"/channels/{channel}/messages/pins/{state['id']}")
            state["pinned"] = True
        except DiscordError as exc:
            if exc.status not in (403, 404):
                raise
            logger.warning("tradeblock how-to: couldn't pin it (%s). The bot needs Pin Messages there", exc)
        _save_json(HOWTO_FILE, state)


_next_try = 0.0


def step() -> None:
    """`tick`, with its failures kept from the board, whose thread this is."""
    global _next_try
    if time.time() < _next_try:
        return
    try:
        tick()
    except Exception as exc:
        _next_try = time.time() + board.RETRY_SECONDS
        logger.warning("tradeblock how-to: %s; trying again in %d min", exc, board.RETRY_SECONDS // 60)
