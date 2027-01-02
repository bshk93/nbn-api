"""The trading card market: members sell cards to each other for NB¥.

**Listing.** A member lists one copy of a card they own (a Base, a numbered
Silver or Gold, a moment) at a price, PRICE_MIN or more with no maximum. The
card stays theirs, and in their binder, until it sells. They can take it down
any time.

**Buying and haggling.** Anyone can buy at the listed price on the spot, or
offer less. The seller can accept an offer, decline it or counter; the buyer can
then accept the counter, come back with another offer, or drop it. One
back-and-forth per buyer per listing, seen only by the two of them. Whoever
didn't speak last can accept, and accepting is the sale. Nothing is held back
while an offer stands, so the buyer's balance is checked again at the sale. An
offer nobody answers lapses after OFFER_DAYS.

**Money.** The buyer pays the price and the seller gets it less FEE, which goes
to nobody: it leaves circulation, and makes passing NB¥ back and forth between
accounts cost something. TRADE_PACKS packs opened before a member can list, buy
or offer is for the same reason: a new account starts with NB¥ and can't be used
to hand it over. The two ledger lines (`card_buy`, `card_sell`) share a `ref`,
`cardsale:{id}`.

**Collected.** A bought card counts like a pulled one, and can finish a team. A
seller keeps the teams they finished, with the date; their card count drops.

Files, under `cards/`:

  market.json       every open listing, with its offers
  sales.json        every sale ever, oldest first. Never trim it: with `by` on
                    the hit, it is a numbered copy's whole history
  market-log.jsonl  append-only log of every listing, offer, counter and decline

A sale writes the NB¥, both binders, the numbered copy's owner, the listing and
the sale record through one `wallet.commit`, under the cards lock. A crash can't
move the money and not the card.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from . import cards, inbox, wallet
from .auth import _resolve_token, get_token_info, load_members
from .constants import logger
from .storage import _load_json, _load_json_shared, log_write

router = APIRouter()

PRICE_MIN = 10
FEE = 0.05
TRADE_PACKS = 5
OFFER_DAYS = 3
TYPO = 10 ** 9   # not a price limit: only stops a number no balance could reach


class ListIn(BaseModel):
    season: str
    card: str
    tier: Literal["base", "silver", "gold", "moment"]
    serial: Optional[int] = None
    price: int = Field(ge=PRICE_MIN, le=TYPO)


class PriceIn(BaseModel):
    price: int = Field(ge=PRICE_MIN, le=TYPO)
    buyer: Optional[str] = None   # whose offer, when it is the seller answering


class DeclineIn(BaseModel):
    buyer: Optional[str] = None


def _market_path():
    return cards.CARDS_DIR / "market.json"


def _sales_path():
    return cards.CARDS_DIR / "sales.json"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now().isoformat(timespec="seconds")


def fee(price: int) -> int:
    return max(1, int(round(price * FEE, 6)))


def _listings() -> list[dict]:
    """The open listings: a seller who is no longer a member has none, and an
    offer that has lapsed, or whose buyer has left, is gone."""
    members = load_members()
    cut = (_now() - timedelta(days=OFFER_DAYS)).isoformat(timespec="seconds")
    return [{**x, "offers": [o for o in x["offers"] if o["at"] >= cut and o["buyer"] in members]}
            for x in _load_json(_market_path(), []) if x["seller"] in members]


def _find(listings: list[dict], listing_id: str) -> dict:
    x = next((x for x in listings if x["id"] == listing_id), None)
    if not x:
        raise HTTPException(404, "That card is no longer for sale")
    return x


def _need_packs(name: str) -> None:
    n = cards._member(name)["opened"]
    if n < TRADE_PACKS:
        raise HTTPException(403, f"You can buy and sell after opening {TRADE_PACKS} packs. You have opened {n}.")


def _label(x: dict) -> str:
    """ "20-21 GSW Stephen Curry, Gold 3/10", for messages and the ledger."""
    if x["tier"] == "moment":
        m = next((m for m in cards._moments().get(x["season"], []) if m["id"] == x["card"]), {})
        what, slug = (f"{m.get('title', 'Moment')}", m.get("slug", x["card"]))
        team, copy = m.get("team", ""), f"{what} {x['serial']}/{cards.MOMENT_RUN}"
    else:
        team, slug = x["card"].split(":", 1)
        copy = "Base" if x["tier"] == "base" else f"{x['tier'].title()} {x['serial']}/{cards.RUN[x['tier']]}"
    last, _, first = slug.partition("-")
    return f"{x['season']} {team} {f'{first} {last}'.replace('-', ' ').title().strip()}, {copy}"


def _log(what: str, who: str, x: dict, **more) -> None:
    row = {"at": _stamp(), "what": what, "member": who, "listing": x["id"], "seller": x["seller"],
           **{k: x[k] for k in ("season", "card", "tier", "serial")}, "listed": x["price"], **more}
    try:
        with (cards.CARDS_DIR / "market-log.jsonl").open("a") as f:
            f.write(json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n")
    except OSError:
        logger.exception("card market: %s on %s not logged", what, x["id"])


def _tell(who: str, text: str, x: dict, buyer: Optional[str] = None) -> None:
    """An inbox message. With `buyer` it is about that offer, and is marked read
    once the member answers it (`_answered`)."""
    try:
        inbox.notify_member(who, text, "/cards/?tab=market", kind="cards",
                            ref=f"cardoffer:{x['id']}:{buyer}" if buyer else None)
    except Exception:
        logger.exception("card market: inbox message to %s failed", who)


def _answered(who: str, x: dict, buyer: str) -> None:
    try:
        inbox.mark_read_where(lambda it: it.get("ref") == f"cardoffer:{x['id']}:{buyer}", who)
    except Exception:
        logger.exception("card market: inbox message to %s not marked read", who)


def _view(x: dict, me: Optional[str]) -> dict:
    """A listing as `me` may see it: offers are between the buyer and the seller."""
    return {**x, "offers": [o for o in x["offers"] if me and me in (x["seller"], o["buyer"])]}


def _me(name: str) -> dict:
    opened = cards._member(name)["opened"]
    return {"name": name, "nbyen": wallet.balance(name), "opened": opened, "can_trade": opened >= TRADE_PACKS}


@router.get("/api/cards/market")
def get_market(season: Optional[str] = None, card: Optional[str] = None, limit: int = 60,
               authorization: Optional[str] = Header(None)):
    """Everything for sale and the newest sales, or one card's with `season` and
    `card` (then every sale). Public; signed in, it has your offers too."""
    me = (_resolve_token(authorization) or {}).get("name")
    with cards._cards_lock:
        listings = _listings()
        sales = _load_json_shared(_sales_path(), [])

    def wanted(x):
        return (not season or x["season"] == season) and (not card or x["card"] == card)
    newest = [s for s in reversed(sales) if wanted(s)]
    return {"rules": {"min": PRICE_MIN, "fee": FEE, "packs": TRADE_PACKS, "offer_days": OFFER_DAYS},
            "listings": [_view(x, me) for x in reversed(listings) if wanted(x)],
            "sales": newest if card else newest[:max(1, min(limit, 200))],
            "me": _me(me) if me else None}


@router.post("/api/cards/market")
def put_up(body: ListIn, info: dict = Depends(get_token_info)):
    """List one copy of a card you own."""
    name = info["name"]
    serial = None if body.tier == "base" else body.serial
    copy = {"season": body.season, "card": body.card, "tier": body.tier, "serial": serial}
    with cards._cards_lock:
        _need_packs(name)
        m = cards._member(name)
        if body.season not in cards._sets() or not cards._owns(name, m, copy, _load_json(cards._hits_path(body.season), [])):
            raise HTTPException(403, "You can only sell cards you have")
        listings = _listings()
        up = sum(x["seller"] == name and all(x[k] == v for k, v in copy.items()) for x in listings)
        if up >= (m["base"][body.season][body.card] if body.tier == "base" else 1):
            raise HTTPException(409, "That card is already for sale")
        x = {"id": secrets.token_hex(6), **copy, "seller": name, "price": body.price, "at": _stamp(), "offers": []}
        cards._save(_market_path(), listings + [x])
        _log("list", name, x)
    log_write(info, f"cards market list {x['id']} {_label(x)} at {body.price}")
    return {"listing": x}


@router.delete("/api/cards/market/{listing_id}")
def take_down(listing_id: str, info: dict = Depends(get_token_info)):
    """Take your own listing down."""
    with cards._cards_lock:
        listings = _listings()
        x = _find(listings, listing_id)
        if x["seller"] != info["name"]:
            raise HTTPException(403, "That isn't your listing")
        cards._save(_market_path(), [y for y in listings if y is not x])
        _log("cancel", info["name"], x)
    for o in x["offers"]:
        _answered(info["name"], x, o["buyer"])
        _answered(o["buyer"], x, o["buyer"])
        _tell(o["buyer"], f"{x['seller']} took {_label(x)} off the market, so your offer is gone.", x)
    log_write(info, f"cards market cancel {listing_id}")
    return {"ok": True}


def _sell(listings: list[dict], x: dict, buyer: str, price: int) -> dict:
    """Move the card and the NB¥. Cards lock held by the caller."""
    seller, season, key = x["seller"], x["season"], x["card"]
    cut = fee(price)
    if wallet.balance(buyer) < price:
        raise HTTPException(402, f"{buyer} doesn't have {price:,} NB¥")
    old, new = cards._member(seller), cards._member(buyer)
    hits = _load_json(cards._hits_path(season), [])
    if not cards._owns(seller, old, x, hits):
        raise HTTPException(409, f"{seller} no longer has that card")
    now, files = _stamp(), {}
    if x["tier"] == "base":
        mine = old["base"][season]
        mine[key] -= 1
        if not mine[key]:
            del mine[key]   # a count of 0 would still read as collected
        theirs = new["base"].setdefault(season, {})
        theirs[key] = theirs.get(key, 0) + 1
    else:
        hit = next(h for h in hits if h["owner"] == seller and h["card"] == key and h["tier"] == x["tier"] and h["serial"] == x["serial"])
        hit.setdefault("by", seller)   # who pulled it, for the copy's history
        hit["owner"] = buyer
        files[cards._hits_path(season)] = hits
    old["showcase"] = [p for p in old.get("showcase", []) if p["season"] != season or cards._owns(seller, old, p, hits)]
    finished = []
    if x["tier"] != "moment":
        owned = set(new["base"].get(season, {})) | {h["card"] for h in hits if h["owner"] == buyer}
        finished = cards.finish_teams(new, season, cards._sets()[season], owned, [key[:3]], now)
    sale = {"id": x["id"], "at": now, **{k: x[k] for k in ("season", "card", "tier", "serial", "seller")}, "buyer": buyer,
            "price": price, "listed": x["price"], "fee": cut, **({"finished": finished} if finished else {})}
    files |= {cards._member_path(seller): old, cards._member_path(buyer): new,
              _market_path(): [y for y in listings if y is not x],
              _sales_path(): _load_json(_sales_path(), []) + [sale]}
    ref, what = f"cardsale:{x['id']}", _label(x)
    wallet.commit([{"member": buyer, "delta": -price, "kind": "card_buy", "reason": f"{what}, from {seller}", "ref": ref},
                   {"member": seller, "delta": price - cut, "kind": "card_sell",
                    "reason": f"{what}, to {buyer} for {price:,} less a {cut:,} fee", "ref": ref}], files)
    _log("sale", buyer, x, price=price)
    return sale


def _sold(info: dict, x: dict, sale: dict) -> dict:
    """Tell everyone who had a stake in it. Outside the lock."""
    what, me = _label(x), info["name"]
    got = f"{sale['price'] - sale['fee']:,}"
    if me == sale["buyer"]:
        _tell(x["seller"], f"{me} bought {what} for {sale['price']:,} NB¥. You got {got} after the fee.", x)
    else:
        _tell(sale["buyer"], f"{me} accepted your offer of {sale['price']:,} NB¥ for {what}. It's in your binder.", x)
    for o in x["offers"]:
        _answered(x["seller"], x, o["buyer"])
        _answered(o["buyer"], x, o["buyer"])
        if o["buyer"] != sale["buyer"]:
            _tell(o["buyer"], f"{what} sold to someone else, so your offer is gone.", x)
    log_write(info, f"cards market sale {sale['id']} {what}: {sale['seller']} to {sale['buyer']} for {sale['price']}")
    return {"sale": sale, "me": _me(me)}


@router.post("/api/cards/market/{listing_id}/buy")
def buy(listing_id: str, body: PriceIn, info: dict = Depends(get_token_info)):
    """Buy at the listed price. `price` is what the buyer was shown."""
    name = info["name"]
    with cards._cards_lock:
        listings = _listings()
        x = _find(listings, listing_id)
        if x["seller"] == name:
            raise HTTPException(409, "That's your own card")
        _need_packs(name)
        if body.price != x["price"]:
            raise HTTPException(409, f"The price is {x['price']:,} NB¥")
        sale = _sell(listings, x, name, x["price"])
    return _sold(info, x, sale)


def _thread(x: dict, name: str, buyer: Optional[str]) -> tuple[str, Optional[dict]]:
    """Whose offer this is about, and the offer if there is one."""
    who = buyer if name == x["seller"] else name
    return who, next((o for o in x["offers"] if o["buyer"] == who), None)


@router.post("/api/cards/market/{listing_id}/offer")
def offer(listing_id: str, body: PriceIn, info: dict = Depends(get_token_info)):
    """Name a price. From a buyer it is an offer, from the seller a counter to
    `buyer`'s offer. Saying a new price replaces your last one."""
    name, price = info["name"], body.price
    with cards._cards_lock:
        listings = _listings()
        x = _find(listings, listing_id)
        buyer, o = _thread(x, name, body.buyer)
        if name == x["seller"]:
            if not o:
                raise HTTPException(404, "That offer is gone")
            if not o["bid"] < price <= x["price"]:
                raise HTTPException(422, f"A counter has to be over their {o['bid']:,} and no more than your {x['price']:,}")
            o.update(ask=price, turn="buyer", at=_stamp())
        else:
            _need_packs(name)
            top = o["ask"] if o and o["turn"] == "buyer" else x["price"]
            if price >= top:
                raise HTTPException(422, f"You can have it for {top:,} NB¥. Offer less than that, or take it.")
            if wallet.balance(name) < price:
                raise HTTPException(402, f"You have {wallet.balance(name):,.0f} NB¥")
            if not o:
                o = {"buyer": name}
                x["offers"].append(o)
            o.update(bid=price, ask=None, turn="seller", at=_stamp())
        cards._save(_market_path(), listings)
        _log("counter" if name == x["seller"] else "offer", name, x, buyer=buyer, price=price)
    _answered(name, x, buyer)
    if name == x["seller"]:
        _tell(buyer, f"{name} countered your {o['bid']:,} NB¥ offer for {_label(x)}: {price:,} NB¥.", x, buyer)
    else:
        _tell(x["seller"], f"{name} offered {price:,} NB¥ for {_label(x)}. You're asking {x['price']:,}.", x, buyer)
    log_write(info, f"cards market offer {listing_id} {price}")
    return {"listing": _view(x, name)}


@router.post("/api/cards/market/{listing_id}/accept")
def accept(listing_id: str, body: PriceIn, info: dict = Depends(get_token_info)):
    """Take the other side's price. `price` is what you were shown, so a new one
    that lands as you tap isn't taken by mistake."""
    name = info["name"]
    with cards._cards_lock:
        listings = _listings()
        x = _find(listings, listing_id)
        buyer, o = _thread(x, name, body.buyer)
        if not o:
            raise HTTPException(404, "That offer is gone")
        side = "seller" if name == x["seller"] else "buyer"
        if o["turn"] != side:
            raise HTTPException(409, "They haven't answered yet")
        price = o["bid"] if side == "seller" else o["ask"]
        if price != body.price:
            raise HTTPException(409, f"The price changed to {price:,} NB¥")
        sale = _sell(listings, x, buyer, price)
    return _sold(info, x, sale)


@router.post("/api/cards/market/{listing_id}/decline")
def decline(listing_id: str, body: DeclineIn, info: dict = Depends(get_token_info)):
    """End the back-and-forth. The listing stays up."""
    name = info["name"]
    with cards._cards_lock:
        listings = _listings()
        x = _find(listings, listing_id)
        buyer, o = _thread(x, name, body.buyer)
        if not o:
            raise HTTPException(404, "That offer is gone")
        x["offers"].remove(o)
        cards._save(_market_path(), listings)
        _log("decline" if name == x["seller"] else "withdraw", name, x, buyer=buyer, price=o["bid"])
    for who in (x["seller"], buyer):
        _answered(who, x, buyer)
    if name == x["seller"]:
        _tell(buyer, f"{name} declined your {o['bid']:,} NB¥ offer for {_label(x)}.", x)
    elif o["turn"] == "buyer":
        _tell(x["seller"], f"{name} turned down your {o['ask']:,} NB¥ counter for {_label(x)}.", x)
    log_write(info, f"cards market decline {listing_id}")
    return {"listing": _view(x, name)}
