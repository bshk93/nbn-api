"""Discord's /card: show off a card from your own binder, front and back.

The picture is `card_image.render`, a screenshot of the site's own card. The
card option autocompletes from the invoker's binder only (their linked
member's), best copies first, and its value names one copy exactly:
`season|card|tier|serial`. Typing a name without picking one shows the best
copy that matches. Only a copy the member holds can be shown.
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import urlencode

from . import card_image, cards
from . import discord as d

TIER_NAME = {"gold": "Gold", "silver": "Silver", "moment": "Moment", "base": "Base"}
TIER_ORDER = {"gold": 0, "moment": 1, "silver": 2, "base": 3}
COLOR = {"gold": 0xDAA520, "silver": 0xA9A9A9, "moment": 0x7B68EE}


class NoCard(Exception):
    pass


def _names() -> dict[str, str]:
    from .players import player_bios_shared, _display_name
    return {slug: _display_name(b.get("name") or slug) for slug, b in player_bios_shared().items()}


def copies(member: str) -> list[dict]:
    """Every copy a member holds, best first: Gold, Moment, Silver, then Base,
    newest season first within each."""
    m = cards._member(member)
    with cards._cards_lock:
        sets = cards._sets()
    moments, names = cards._moments(), _names()
    out = []
    for season in sets:
        traded = {cards._key(c): len(c) > 2 and bool(c[2]) for c in sets[season]}
        mo = {x["id"]: x for x in moments.get(season, [])}

        def add(card: str, tier: str, serial: Optional[int]):
            if tier == "moment":
                x = mo.get(card)
                if not x:
                    return
                who, what = names.get(x.get("slug"), x.get("player") or x.get("slug") or ""), x.get("title") or "Moment"
                team = x.get("team", "")
            else:
                team, _, slug = card.partition(":")
                who, what = names.get(slug, slug), f"{team} 20{season}" + (" Traded" if traded.get(card) else "")
            out.append({"season": season, "card": card, "tier": tier, "serial": serial, "player": who, "team": team,
                        "label": f"{who} · {what} · {TIER_NAME[tier]}" + (f" {serial}/{card_image_run(tier)}" if serial else "")})

        for h in cards._load_json_shared(cards._hits_path(season), []):
            if h["owner"] == member:
                add(h["card"], h["tier"], h["serial"])
        for card, n in m["base"].get(season, {}).items():
            if n > 0 and card in traded:
                add(card, "base", None)
    out.sort(key=lambda c: (c["serial"] or 0, c["player"], c["card"]))
    out.sort(key=lambda c: c["season"], reverse=True)
    out.sort(key=lambda c: TIER_ORDER[c["tier"]])
    return out


def card_image_run(tier: str) -> int:
    return cards.MOMENT_RUN if tier == "moment" else cards.RUN[tier]


def value_of(c: dict) -> str:
    return f"{c['season']}|{c['card']}|{c['tier']}|{c['serial'] or ''}"


def choices(q: str, invoker: dict) -> list[dict]:
    """Autocomplete: the invoker's own copies that match what they've typed."""
    from .discord_commands import AUTOCOMPLETE_LIMIT, _rank
    member = d.member_by_discord_id(invoker.get("id", ""))
    if not member:
        return []
    hits = [(r, i, c) for i, c in enumerate(copies(member)) if (r := _rank(q, c["label"])) is not None]
    hits.sort(key=lambda h: (h[0], h[1]))
    return [{"name": c["label"][:100], "value": value_of(c)} for _, _, c in hits[:AUTOCOMPLETE_LIMIT]]


def pick(member: str, raw: str) -> dict:
    """The copy a /card value names, or else the best copy matching the text."""
    from .discord_commands import _rank
    mine = copies(member)
    if raw.count("|") == 3:
        season, card, tier, serial = raw.split("|")
        found = next((c for c in mine if (c["season"], c["card"], c["tier"], str(c["serial"] or "")) == (season, card, tier, serial)), None)
        if found:
            return found
        raise NoCard("That card isn't in your binder.")
    q = d._norm(raw)
    ranked = sorted(((r, i, c) for i, c in enumerate(mine) if (r := _rank(q, c["label"])) is not None), key=lambda h: (h[0], h[1]))
    if not ranked:
        raise NoCard(f"You don't have a card matching **{raw}**." if mine else "Your binder is empty. Open a pack at nbn.today/cards.")
    return ranked[0][2]


def card_response(invoker: dict, raw: str) -> dict:
    member = d.member_by_discord_id(invoker.get("id", ""))
    if not member:
        return d._error("Your Discord account isn't linked to an NBN member yet. Ask an admin to /link you.")
    try:
        c = pick(member, raw)
    except NoCard as e:
        return d._error(str(e))
    try:
        png = card_image.render(c["season"], c["card"], c["tier"], c["serial"])
    except card_image.Busy as e:
        return d._error(str(e))
    except Exception:
        d.logger.exception("cards: /card could not draw %s", c)
        return d._error("That card couldn't be drawn just now. Try again in a minute.")
    if c["tier"] == "moment":
        link = {"tab": "binder", "member": member, "season": c["season"]}
    else:
        link = {"tab": "card", "season": c["season"], "card": c["card"], "member": member}
    copy = f"{TIER_NAME[c['tier']]} {c['player']}" + (f", {c['serial']} of {card_image_run(c['tier'])}" if c["serial"] else "")
    embed = {
        "title": copy,
        "description": f"**{member}** shows off a card from their binder: {c['label'].rsplit(' · ', 1)[0]}",
        "url": f"https://nbn.today/cards/?{urlencode(link)}",
        "color": COLOR.get(c["tier"], d.NBN_BLUE),
        "image": {"url": "attachment://card.png"},
        "footer": {"text": "nbn.today/cards"},
    }
    return {"type": d.CHANNEL_MESSAGE, "data": {"embeds": [embed]}, "_files": [("card.png", png, "image/png")]}
