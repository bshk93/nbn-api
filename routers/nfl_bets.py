"""NB¥ bets on the sister NFL league's games (nfl.nbn.today's Betting page).

The NFL site prices its games itself (Rodney's `bettingOdds`, run on the
server by nbnfl-api's `book.js`), and its results are its box scores. Before
2026-12-10 its bets were play money kept inside the league data, which any of
its GMs can edit. Now they are NB¥, so the money is kept here:

  * **This file holds every bet** (`nfl-bets.json`): who, which game, the
    stake and the price taken. A payout is worked out here from those, so the
    NFL service can only say how a bet ended (won, lost, push, cancel), never
    how much it pays.
  * **The NFL service is the only caller of the writes** (nbnfl-api on this
    box, with the shared secret NBNFL_SERVICE_TOKEN, as routers/nfl_accounts.py).
    It names the member from their nbn.today sign-in, quotes the price from the
    league, closes a week once any of its box scores is in, and settles.
  * **The cap is NBN's**: NB¥200 a game per member, all their bets on it
    together (`bets.NBY_MAX_WAGER`), so a badly priced long shot can't pay
    thousands.
  * **Parlays and futures** (his page added them 2026-12): a parlay is 2 to 6
    legs from different games of one week at his `parlayOdds` (+2000 at most),
    NB¥50 a week in parlays per member, all together (his
    `parlayWeeklyStake`). A future is a season-long market (`sb`, `div-…`,
    `award-…`, `lead-…`) at the price locked when placed, NB¥200 a market per
    member (his `futuresMaxStake`). Neither counts toward a game's cap, as on
    his page.

Money moves through `wallet.commit` like every other NB¥: `nfl_wager` when a bet
is placed, `nfl_payout` (stake plus winnings) when it wins, `nfl_refund` (the
stake) on a push or a cancel. A lost bet moves nothing more.
"""
from __future__ import annotations

import math
import re
import secrets
import threading
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from . import wallet
from .auth import load_members
from .bets import NBY_MAX_WAGER
from .constants import DATA_DIR
from .nfl_accounts import _require_service
from .storage import _load_json, log_write

router = APIRouter()

NFL_BETS_FILE = DATA_DIR / "nfl-bets.json"
GAME = re.compile(r"^[A-Z]{2,3}@[A-Z]{2,3}$")
# His prices top out near +3200 (a 3% chance); anything past this is a bug.
MAX_ODDS = 5000
PARLAY_MAX_ODDS = 2000   # his parlayMaxOdds
PARLAY_WEEKLY = 50       # his parlayWeeklyStake: all of a member's parlays in a week together
FUTURES_MARKET_MAX = 200  # his futuresMaxStake: all of a member's bets on one market together
MARKET = re.compile(r"^[a-z]+-?[A-Za-z0-9-]{0,50}$")
_lock = threading.Lock()


def _load() -> list[dict]:
    return _load_json(NFL_BETS_FILE, [])


def profit(stake: int, odds: int) -> int:
    """Winnings on top of the stake: his `bettingProfit`, so both sites agree."""
    return math.floor(stake * odds / 100 if odds > 0 else stake * 100 / -odds)


def open_stakes() -> dict[str, float]:
    """NB¥ each member has riding on NFL bets that haven't settled."""
    out: dict[str, float] = {}
    for b in _load():
        if b["status"] == "open":
            out[b["member"]] = out.get(b["member"], 0.0) + b["stake"]
    return out


class LegIn(BaseModel):
    game: str
    type: Literal["spread", "ml", "total"]
    side: str
    line: Optional[float] = None
    odds: int


class BetIn(BaseModel):
    member: str
    season: int
    week: Optional[int] = None      # every kind but a future
    game: Optional[str] = None      # a single bet
    type: Literal["spread", "ml", "total", "parlay", "future"]
    side: Optional[str] = None      # a single bet or a future
    line: Optional[float] = None
    legs: Optional[list[LegIn]] = None  # a parlay
    market: Optional[str] = None    # a future
    odds: int
    stake: int
    label: str = ""


def _check_game(g: LegIn | BetIn) -> None:
    """One game's spread, moneyline or total: the side, line and odds fit."""
    if not g.game or not GAME.match(g.game) or g.side not in (*g.game.split("@"), "over", "under"):
        raise HTTPException(status_code=422, detail="Not a game and side on the board")
    if (g.side in ("over", "under")) != (g.type == "total"):
        raise HTTPException(status_code=422, detail="Over and under go with totals only")
    if not (100 <= abs(g.odds) <= MAX_ODDS):
        raise HTTPException(status_code=422, detail=f"Odds {g.odds} are off the board")
    if (g.line is None) == (g.type in ("spread", "total")) or (g.line is not None and abs(g.line) > 200):
        raise HTTPException(status_code=422, detail="Spreads and totals need a line; moneylines don't")


def _describe(bet: dict) -> str:
    if bet["type"] == "parlay":
        return bet.get("label") or f"{len(bet['legs'])}-leg parlay"
    return bet.get("label") or bet.get("game") or bet.get("market") or bet["type"]


class SettleIn(BaseModel):
    result: Literal["won", "lost", "push", "cancel"]
    legs: Optional[list[Literal["won", "lost", "push", "open"]]] = None  # a won parlay: how each leg ended
    by: str = ""


def _decimal(odds: int) -> float:
    return 1 + odds / 100 if odds > 0 else 1 + 100 / -odds


def parlay_to_win(bet: dict, legs: Optional[list[str]]) -> int:
    """A won parlay's winnings: his parlaySettle. A pushed leg drops out and the
    parlay pays on the legs left; never more than the price taken."""
    if not legs or len(legs) != len(bet["legs"]) or all(x == "won" for x in legs):
        return bet["to_win"]
    won = [leg for leg, x in zip(bet["legs"], legs) if x == "won"]
    if not won:
        return 0
    d = math.prod(_decimal(leg["odds"]) for leg in won)
    odds = won[0]["odds"] if len(won) == 1 else max(100, min(PARLAY_MAX_ODDS, math.floor((d - 1) * 100)))
    return min(bet["to_win"], profit(bet["stake"], odds))


@router.get("/api/nfl-bets")
def list_bets(season: Optional[int] = None, member: Optional[str] = None):
    """Public, like every NB¥ bet. With `member`, also their wallet balance."""
    bets = [b for b in _load() if season is None or b["season"] == season]
    out: dict = {"bets": bets, "max_stake": int(NBY_MAX_WAGER)}
    if member:
        out["balance"] = wallet.balance(member)
    return out


@router.post("/api/nfl-bets")
def place(body: BetIn, x_nbnfl_service: Optional[str] = Header(None)):
    _require_service(x_nbnfl_service)
    if body.member not in load_members():
        raise HTTPException(status_code=404, detail=f"No nbn.today member named '{body.member}'")
    if not (2000 <= body.season <= 2100) or (body.type != "future" and not (body.week and 1 <= body.week <= 22)):
        raise HTTPException(status_code=422, detail="Bad season or week")
    if body.type == "parlay":
        legs = body.legs or []
        if not (2 <= len(legs) <= 6) or len({l.game for l in legs}) != len(legs):
            raise HTTPException(status_code=422, detail="A parlay is 2 to 6 legs, one per game")
        for leg in legs:
            _check_game(leg)
        if not (100 <= body.odds <= PARLAY_MAX_ODDS):
            raise HTTPException(status_code=422, detail=f"Parlay odds {body.odds} are off the board")
    elif body.type == "future":
        if not body.market or not MARKET.match(body.market) or not body.side or len(body.side) > 1500:
            raise HTTPException(status_code=422, detail="Not a futures market and side")
        if not (100 <= abs(body.odds) <= MAX_ODDS):
            raise HTTPException(status_code=422, detail=f"Odds {body.odds} are off the board")
    else:
        _check_game(body)
    if body.stake < 1:
        raise HTTPException(status_code=422, detail="Bet at least NB¥1")
    with _lock, wallet.lock:
        bets = _load()
        mine = [b for b in bets if b["member"] == body.member and b["season"] == body.season and b["status"] != "cancel"]
        if body.type == "parlay":
            riding = sum(b["stake"] for b in mine if b["type"] == "parlay" and b["week"] == body.week)
            cap, what = PARLAY_WEEKLY, "a week in parlays"
        elif body.type == "future":
            riding = sum(b["stake"] for b in mine if b["type"] == "future" and b.get("market") == body.market)
            cap, what = FUTURES_MARKET_MAX, "a futures market"
        else:
            riding = sum(b["stake"] for b in mine if b.get("game") == body.game and b.get("week") == body.week)
            cap, what = int(NBY_MAX_WAGER), "a game"
        if riding + body.stake > cap:
            raise HTTPException(status_code=422, detail=f"NB¥{cap} {what} at most. You have NB¥{riding} on it, "
                                                        f"so NB¥{max(cap - riding, 0)} more" if riding
                                else f"NB¥{cap} {what} at most")
        bet = {"id": secrets.token_hex(8), **body.model_dump(), "label": body.label.strip()[:120],
               "to_win": profit(body.stake, body.odds), "status": "open",
               "placed_at": datetime.now(timezone.utc).isoformat()}
        for k in ("line", "week", "game", "side", "legs", "market"):
            if bet[k] is None:
                del bet[k]
        for leg in bet.get("legs", []):
            if leg["line"] is None:
                del leg["line"]
        bets.append(bet)
        wallet.commit([{"member": body.member, "delta": -body.stake, "kind": "nfl_wager",
                        "reason": f"NFL bet: {_describe(bet)}" + (f" (wk {body.week})" if body.week else f" ({body.season})"),
                        "ref": f"nflbet:{bet['id']}"}], {NFL_BETS_FILE: bets})
    log_write({"name": f"nbnfl:{body.member}"}, f"POST nfl-bets — NB¥{body.stake} on {_describe(bet)} {body.type} {body.odds}")
    return {**bet, "balance": wallet.balance(body.member)}


@router.post("/api/nfl-bets/{bet_id}/settle")
def settle(bet_id: str, body: SettleIn, x_nbnfl_service: Optional[str] = Header(None)):
    """End an open bet. `cancel` is the bettor taking it back before the week closes, or an
    NFL commissioner refunding it (`by` names them)."""
    _require_service(x_nbnfl_service)
    with _lock, wallet.lock:
        bets = _load()
        bet = next((b for b in bets if b["id"] == bet_id), None)
        if bet is None:
            raise HTTPException(status_code=404, detail="No such bet")
        if bet["status"] != "open":
            return bet  # already settled: settling twice is a no-op, never a second payout
        what = _describe(bet)
        lines = []
        if body.result == "won":
            if bet["type"] == "parlay":
                bet["to_win"] = parlay_to_win(bet, body.legs)
            lines = [{"member": bet["member"], "delta": bet["stake"] + bet["to_win"], "kind": "nfl_payout",
                      "reason": f"NFL bet won: {what}", "ref": f"nflbet-paid:{bet_id}"}]
        elif body.result in ("push", "cancel"):
            how = ("pushed" if body.result == "push" else "cancelled" if body.by in ("", bet["member"])
                   else f"refunded by {body.by}")  # a commissioner's refund names them
            lines = [{"member": bet["member"], "delta": bet["stake"], "kind": "nfl_refund",
                      "reason": f"NFL bet {how}: {what}", "ref": f"nflbet-paid:{bet_id}"}]
        bet["status"] = body.result
        bet["settled_at"] = datetime.now(timezone.utc).isoformat()
        wallet.commit(lines, {NFL_BETS_FILE: bets})
    log_write({"name": f"nbnfl:{body.by or 'settle'}"}, f"POST nfl-bets/{bet_id}/settle — {body.result}")
    return bet
