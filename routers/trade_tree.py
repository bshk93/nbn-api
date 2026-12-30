"""A trade tree: what one team turned a trade into.

`GET /api/trade-tree/{txn_id}?team=DAL` starts at that trade, takes everything
DAL received, and follows each asset forward:

- a player: his next move away from DAL. Traded → recurse into what DAL got
  back in that trade. Released, renounced, voided, claimed or signed elsewhere
  → the branch ends there. No later move → still on DAL's roster, or nothing
  on record.
- a pick: its next move out of DAL (the structured ledger, or the text-era
  backfill in pick-history.json). Traded → recurse. Never traded and drafted
  by DAL → the drafted player, followed like any other. Drafted by someone
  else (a protected band that didn't convey) or still in the future → it ends.

One side only, on purpose: both sides of a big deal branch into dozens of
nodes. The page offers each team in the trade as its own tree.

Picks carry the backfill's `confidence` (stated / inferred / unclear), so the
page can draw a link that was worked out, not posted, as one.
"""
from __future__ import annotations

import re
from typing import Optional

from fastapi import APIRouter, HTTPException

from .constants import DATA_DIR, PICK_HISTORY_FILE, PLAYER_BIOS_FILE, TRANSACTIONS_FILE, VALID_TEAMS
from .names import player_name
from .pick_history import _summary
from .storage import _load_json_shared, read_csv

router = APIRouter()

MAX_DEPTH = 8
MAX_NODES = 250


def _rnd(r) -> str:
    return "2nd" if r == 2 else "1st"


class _Tree:
    def __init__(self):
        txns = _load_json_shared(TRANSACTIONS_FILE, [])
        self.bios = _load_json_shared(PLAYER_BIOS_FILE, {})
        ph = _load_json_shared(PICK_HISTORY_FILE, {"moves": [], "drafts": []})
        # Ledger order: date, then when it was entered, then file position.
        ordered = sorted(enumerate(txns), key=lambda it: (it[1].get("date") or "", it[1].get("created_at") or "", it[0]))
        self.order = {t["id"]: i for i, (_, t) in enumerate(ordered)}
        self.txns = {t["id"]: t for t in txns}
        self.dates = [t.get("date") or "" for _, t in ordered]
        # player slug -> [(order, txn)]
        self.player_events: dict[str, list] = {}
        # (year, round, orig) -> [move]: every move of a pick, both sources
        self.pick_moves: dict[tuple, list] = {}
        structured = set()
        for _, t in ordered:
            o = self.order[t["id"]]
            d = t.get("details") or {}
            if t.get("type") == "trade":
                for tr in d.get("transfers") or []:
                    for a in tr.get("assets") or []:
                        if a.get("type") == "player" and a.get("slug"):
                            self.player_events.setdefault(a["slug"], []).append((o, t))
                        elif a.get("type") == "pick" and a.get("orig"):
                            k = (a.get("year"), a.get("round"), a["orig"])
                            structured.add((t["id"],) + k)
                            self._add_pick(k, {"order": o, "trade_id": t["id"], "date": t.get("date"),
                                               "from": tr.get("from_team"), "to": tr.get("to_team"),
                                               "pick": a, "confidence": "stated"})
            elif d.get("player"):
                self.player_events.setdefault(d["player"], []).append((o, t))
        for m in ph.get("moves", []):
            p = m.get("pick") or {}
            origs = p.get("origs") or ([p["orig"]] if p.get("orig") else [])
            o = self.order.get(m.get("trade_id"), self._order_on(m.get("date") or "") - 0.5)
            mm = dict(m, order=o)   # one object under each orig, so a share is listed once
            for orig in origs:
                k = (p.get("year"), p.get("round"), orig)
                if m.get("trade_id") and (m["trade_id"],) + k in structured:
                    continue
                self._add_pick(k, mm)
        for ms in self.pick_moves.values():
            ms.sort(key=lambda m: m["order"])
        self.drafts = {(d["year"], d["round"], d["orig"]): d for d in ph.get("drafts", [])}
        self.rosters: dict[str, set] = {}
        self.nodes = 0
        self.seen: set = set()

    def _add_pick(self, k, m):
        self.pick_moves.setdefault(k, []).append(m)

    def _order_on(self, date: str) -> float:
        """Order of the first ledger entry on or after `date`."""
        lo, hi = 0, len(self.dates)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.dates[mid] < date:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _name(self, slug: str) -> str:
        raw = (self.bios.get(slug) or {}).get("name")
        return player_name(raw) if raw else slug

    def _on_roster(self, slug: str, team: str) -> bool:
        if team not in self.rosters:
            path = DATA_DIR / f"{team.lower()}-roster.csv"
            self.rosters[team] = {r.get("SLUG") for r in read_csv(path)[1]} if path.exists() else set()
        return slug in self.rosters[team]

    def _title(self, t: dict) -> str:
        m = re.match(r"\s*trade\s*#?\s*0*(\w+)", t.get("description") or "", re.I)
        return f"Trade {m.group(1)}" if m else ""

    def _pick_label(self, p: dict, orig: Optional[str] = None) -> str:
        y, r = p.get("year"), p.get("round")
        if p.get("swap_orig"):
            mine = "/".join(p["origs"]) if p.get("origs") else (p.get("orig") or orig)
            return f"{y} {mine} {_rnd(r)} swap right (with {p['swap_orig']})"
        if p.get("origs") and p.get("rank"):
            which = {1: "better", 2: "worse"}.get(p["rank"], f"#{p['rank']}") if len(p["origs"]) == 2 else f"#{p['rank']}"
            return f"{y} {'/'.join(p['origs'])} {_rnd(r)} ({which})"
        if p.get("slot"):
            return f"{y} {p.get('orig') or orig} {_rnd(r)} (#{p['slot']})"
        band = p.get("band")
        tail = f" (picks {band[0]}–{band[1]})" if band else (f" (top-{p['protect_top']} protected)" if p.get("protect_top") else "")
        return f"{y} {p.get('orig') or orig} {_rnd(r)}{tail}"

    # ── following ───────────────────────────────────────────────────────────
    def trade(self, txn_id: str, team: str, depth: int) -> dict:
        t = self.txns[txn_id]
        self.nodes += 1
        self.seen.add((txn_id, team))
        teams = sorted({x for tr in (t.get("details") or {}).get("transfers") or [] for x in (tr.get("from_team"), tr.get("to_team")) if x}
                       | set((t.get("details") or {}).get("teams") or []))
        node = {"id": txn_id, "date": t.get("date"), "title": self._title(t),
                "text": (t.get("description") or "").strip()[:600] or _summary(t, self.bios),
                "team": team, "teams": teams, "got": [], "gave": []}
        o = self.order[txn_id]
        got_picks = set()
        for tr in (t.get("details") or {}).get("transfers") or []:
            for a in tr.get("assets") or []:
                side = "got" if tr.get("to_team") == team else "gave" if tr.get("from_team") == team else None
                if not side:
                    continue
                if a.get("type") == "player" and a.get("slug"):
                    label = self._name(a["slug"])
                    if side == "gave":
                        node["gave"].append(label)
                    else:
                        node["got"].append({"kind": "player", "slug": a["slug"], "label": label,
                                            "outcome": self.player(a["slug"], team, o, depth)})
                elif a.get("type") == "pick" and a.get("orig"):
                    label = self._pick_label(a)
                    if side == "gave":
                        node["gave"].append(label)
                    else:
                        got_picks.add((a.get("year"), a.get("round"), a["orig"]))
                        node["got"].append({"kind": "pick", "label": label, "confidence": "stated",
                                            "outcome": self.pick(a, a["orig"], team, o, depth)})
        # Text-era picks: the backfill's moves for this trade.
        done = set()
        for k, ms in self.pick_moves.items():
            for m in ms:
                if m.get("trade_id") != txn_id or k in got_picks:
                    continue
                p = m.get("pick") or {}
                if id(m) in done:
                    continue
                done.add(id(m))
                label = self._pick_label(p, k[2])
                if m.get("to") == team:
                    node["got"].append({"kind": "pick", "label": label, "confidence": m.get("confidence"),
                                        "note": m.get("note") if m.get("confidence") != "stated" else None,
                                        "outcome": self.pick(p, k[2], team, o, depth)})
                elif m.get("from") == team:
                    node["gave"].append(label)
                node["teams"] = sorted(set(node["teams"]) | {x for x in (m.get("from"), m.get("to")) if x})
        return node

    def player(self, slug: str, team: str, after: float, depth: int) -> dict:
        for o, t in self.player_events.get(slug, []):
            if o <= after:
                continue
            d, ty = t.get("details") or {}, t.get("type")
            if ty == "trade":
                for tr in d.get("transfers") or []:
                    if tr.get("from_team") == team and any(a.get("slug") == slug for a in tr.get("assets") or []):
                        return self._traded(t, team, depth)
                continue
            if d.get("team") == team and ty in ("release", "renounce", "void_player"):
                what = {"release": "released", "renounce": "renounced", "void_player": "contract voided"}[ty]
                return {"type": "ended", "how": what, "date": t.get("date")}
            if ty == "waiver_claim" and d.get("team") and d["team"] != team:
                return {"type": "ended", "how": f"claimed off waivers by {d['team']}", "date": t.get("date")}
            if ty == "sign" and d.get("team") and d["team"] != team:
                return {"type": "ended", "how": f"signed with {d['team']}", "date": t.get("date")}
            if ty == "offer_sheet_decision" and d.get("signing_team") and d["signing_team"] != team:
                return {"type": "ended", "how": f"signed an offer sheet with {d['signing_team']}", "date": t.get("date")}
        if self._on_roster(slug, team):
            return {"type": "ended", "how": f"still on {team}"}
        return {"type": "ended", "how": "no later move on record"}

    def pick(self, p: dict, orig: str, team: str, after: float, depth: int) -> dict:
        if p.get("swap_orig"):
            # A right, not a pick: the draft says which pick it took, not this tree.
            return {"type": "ended", "how": "a swap right; see the pick's history for how it settled"}
        k = (p.get("year"), p.get("round"), orig)
        for m in self.pick_moves.get(k, []):
            if m["order"] <= after or m.get("from") != team:
                continue
            if m.get("trade_id") and m["trade_id"] in self.txns:
                return self._traded(self.txns[m["trade_id"]], team, depth, m.get("confidence"))
            return {"type": "ended", "how": f"went to {m.get('to')} (no recorded trade)", "date": m.get("date"),
                    "confidence": m.get("confidence")}
        d = self.drafts.get(k)
        if d:
            if d["team"] != team:
                return {"type": "ended", "how": f"conveyed to {d['team']}, who drafted {self._name(d['player'])}"}
            after_draft = self._order_on(f"{d['year']}-06-01") - 0.5
            return {"type": "drafted", "slot": d["slot"], "slug": d["player"], "label": self._name(d["player"]),
                    "then": self.player(d["player"], team, after_draft, depth)}
        return {"type": "ended", "how": f"still held by {team}" if (p.get("year") or 0) >= 2027 else "no later move on record"}

    def _traded(self, t: dict, team: str, depth: int, confidence: Optional[str] = None) -> dict:
        out = {"type": "traded", "id": t["id"], "date": t.get("date"), "title": self._title(t)}
        if confidence and confidence != "stated":
            out["confidence"] = confidence
        if (t["id"], team) in self.seen:
            out["repeat"] = True   # already drawn elsewhere in this tree
            return out
        if depth >= MAX_DEPTH or self.nodes >= MAX_NODES:
            out["more"] = True     # past the cap: the page links to this trade's own tree
            return out
        out["trade"] = self.trade(t["id"], team, depth + 1)
        return out


    def teams_of(self, txn_id: str) -> list:
        t = self.txns[txn_id]
        d = t.get("details") or {}
        out = {x for tr in d.get("transfers") or [] for x in (tr.get("from_team"), tr.get("to_team")) if x} | set(d.get("teams") or [])
        out |= {x for ms in self.pick_moves.values() for m in ms if m.get("trade_id") == txn_id for x in (m.get("from"), m.get("to")) if x}
        return sorted(out)


@router.get("/api/trade-tree/{txn_id}")
def get_trade_tree(txn_id: str, team: Optional[str] = None):
    """What `team` turned this trade into, asset by asset. No team: the first
    team in the trade, alphabetically."""
    tree = _Tree()
    t = tree.txns.get(txn_id)
    if not t or t.get("type") != "trade":
        raise HTTPException(404, "Trade not found")
    if not team:
        teams = tree.teams_of(txn_id)
        if not teams:
            raise HTTPException(400, "No team is named in this trade.")
        team = teams[0]
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(400, f"Unknown team '{team}'.")
    root = tree.trade(txn_id, team, 0)
    if team not in root["teams"]:
        raise HTTPException(400, f"{team} isn't in this trade.")
    return {"team": team, "root": root, "nodes": tree.nodes, "capped": tree.nodes >= MAX_NODES}
