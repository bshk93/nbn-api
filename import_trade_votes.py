"""One-time import: the emoji reactions on past trade posts become trade votes.

Before the vote buttons (routers/trade_votes.py), the league voted on a trade
by reacting to its post in #transactions with a team's logo. A logo means "they
won the trade", and ⚖️ means "even" (both confirmed 2026-12-28). This reads those reactions and stores
them as votes, so /trades/ covers every trade.

Two steps, so a person reads the result before anything is saved:

    cd ~/projects/nbn-api
    venv/bin/python import_trade_votes.py                      # reads Discord, writes the plan, saves no votes
    venv/bin/python import_trade_votes.py --apply              # saves the votes in the plan

The plan is ~/trade-votes-plan.json. It holds member names, never Discord ids.
Every channel whose name contains "transactions" is read, the dated archives
included. Slow on purpose: one request at a time, a few minutes in all.

Rules:
* A post is matched to the ledger by its teams, trade number and date. No
  single match: reported, not imported.
* Only the logos of teams in that trade count. Others are reported; if one is a
  team's logo under a name this can't read, pass --emoji name=TEAM and rerun.
* Someone who picked two teams, or a team and ⚖️, has no clear vote, and is
  skipped.
* A linked Discord account votes by name. Anyone else only adds to the count.
* What each team got comes from the post, since backfilled ledger rows leave
  the picks out. Ratings are from the trade's date. Contracts then aren't on
  file, so none are shown.
* Rerunning replaces what an earlier import saved. A vote cast with a button
  or on the site always stays, and wins over the same member's reaction.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import resolve_discord_trades as rt
from season_clock import season_for_date

API = "https://discord.com/api/v10"
EVEN = "even"                   # trade_votes.EVEN
PLAN = Path.home() / "trade-votes-plan.json"
NUMBER_RE = re.compile(r"(?i)^\W*trade\s*#?\s*(\d+)")
RELEASE_RE = re.compile(rf"(?im)^[ \t]*(?P<team>{rt._alias_pattern})\b[ \t]*releases?[ \t]*:?[ \t]*(?P<rest>[^\n]*)")
MENTION_RE = re.compile(r"<@[&!]?\d+>|<a?:\w+:\d+>")


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


# "jazz", "utahjazz", "uta" -> UTA
EMOJI_NAMES = {}
for _abbr, _names in rt.TEAM_ALIASES.items():
    for _n in _names:
        EMOJI_NAMES[_squash(_n)] = _abbr
        EMOJI_NAMES[_squash(_names[1] + _n)] = _abbr
        EMOJI_NAMES[_squash(_n) + "tb"] = _abbr      # the server's throwback logos: "wolvestb"
EMOJI_NAMES |= {"spurms": "SAS", "pistonslogo": "DET"}
SCALES = "\u2696"               # ⚖, with or without the emoji variation selector


def emoji_team(name: str, extra: dict | None = None) -> str | None:
    """The team an emoji name stands for: "UTA", "jazz", "utah_jazz",
    "jazz_logo", "nba_uta2". None when it isn't clearly one team."""
    if extra and name in extra:
        return extra[name]
    if _squash(name) in EMOJI_NAMES:
        return EMOJI_NAMES[_squash(name)]
    words = [w for w in re.split(r"[^A-Za-z]+|(?<=[a-z])(?=[A-Z])", name) if w]
    found = {EMOJI_NAMES[w.lower()] for w in words if w.lower() in EMOJI_NAMES}
    return found.pop() if len(found) == 1 else None


# ── reading a post ────────────────────────────────────────────────────────────

def parse_post(content: str) -> dict | None:
    """{number, sides: [{team, receives: [str], releases: [str]}]}, or None
    when it isn't a trade post."""
    text = rt.normalize_for_parsing(MENTION_RE.sub("", content or "")).strip()
    releases: dict[str, list[str]] = {}
    for m in RELEASE_RE.finditer(text):
        releases.setdefault(rt._alias_to_abbr[m["team"].lower()], []).extend(rt.split_assets(m["rest"]))
    text = RELEASE_RE.sub("", text)
    sides: dict[str, list[str]] = {}
    for m in rt.BLOCK_RE.finditer(text):
        # An asset list ends at a blank line; anything after it is a note.
        rest = re.split(r"\n\s*\n", m["rest"].strip())[0].replace("\n", " ")
        sides.setdefault(rt._alias_to_abbr[m["team"].lower()], []).extend(rt.split_assets(rest))
    if len(sides) < 2:
        return None
    number = NUMBER_RE.match(text)
    return {"number": int(number[1]) if number else None,
            "sides": [{"team": t, "receives": got, "releases": releases.get(t, [])}
                      for t, got in sides.items()]}


def match_trade(post: dict, day: str, trades: list[dict]) -> dict | None:
    """The one ledger trade this post announced, or None."""
    teams = {s["team"] for s in post["sides"]}
    when = date.fromisoformat(day)
    def apart(t):
        return abs((date.fromisoformat(t["date"]) - when).days)

    def number(t):
        m = NUMBER_RE.match(t.get("description") or "")
        return int(m[1]) if m else None
    near = [t for t in trades if set(t["details"].get("teams") or []) == teams and apart(t) <= 14]
    same = [t for t in near if post["number"] is not None and number(t) == post["number"]]
    if len(same) == 1:
        return same[0]
    # A ledger row typed without its number: same teams within three days.
    if not same:
        loose = [t for t in near if number(t) is None and apart(t) <= 3]
        if len(loose) == 1:
            return loose[0]
        # The ledger leaves out a team that only moved an old pick, or names
        # one the post doesn't: the number, two teams and the date still agree.
        part = [t for t in trades if post["number"] is not None and number(t) == post["number"]
                and apart(t) <= 3 and len(teams & set(t["details"].get("teams") or [])) >= 2]
        if len(part) == 1:
            return part[0]
    return None


def _rating(slug: str, day: str, ovrs: dict) -> int | None:
    past = [e["ovr"] for e in ovrs.get(slug) or [] if e["date"] <= day]
    return past[-1] if past else None


def build_sides(post: dict, txn: dict, bios: dict, ovrs: dict, display) -> list[dict]:
    """The post's own assets, each player linked to his page when the ledger
    row names him on that side."""
    players: dict[str, list[tuple[str, str]]] = {}
    for tr in txn["details"].get("transfers") or []:
        for a in tr.get("assets") or []:
            if a.get("type") == "player" and a.get("slug"):
                players.setdefault(tr["to_team"], []).append((a["slug"], tr["from_team"]))
    out = []
    for s in post["sides"]:
        rows = []
        left = list(players.get(s["team"], []))
        for piece in s["receives"]:
            row, ovr = {"name": piece.strip(" .")}, None
            hit = next((p for p in left if _squash(display(p[0], bios)) and
                        _squash(display(p[0], bios)).removesuffix("jr") in _squash(piece)), None)
            if hit and not re.match(r"(?i)rights", piece):
                left.remove(hit)
                ovr = _rating(hit[0], txn["date"], ovrs)
                row = {"slug": hit[0], "name": row["name"], "from": hit[1]}
                if ovr:
                    row["detail"] = f"{ovr} OVR"
            elif len(post["sides"]) == 2:
                row["from"] = next(o["team"] for o in post["sides"] if o["team"] != s["team"])
            rows.append((0 if "slug" in row else 1, -(ovr or 0), row))
        # One player and one name left over: a nickname or a typo ("KCP").
        spare = [r for r in rows if "slug" not in r[2] and not rt.PICK_RE.search(r[2]["name"])]
        if len(left) == 1 and len(spare) == 1:
            slug, frm = left[0]
            ovr = _rating(slug, txn["date"], ovrs)
            rows[rows.index(spare[0])] = (0, -(ovr or 0), {
                "slug": slug, "name": spare[0][2]["name"], "from": frm, **({"detail": f"{ovr} OVR"} if ovr else {})})
        out.append({"team": s["team"], "receives": [r for _, _, r in sorted(rows, key=lambda x: x[:2])],
                    "releases": [{"name": n} for n in s["releases"]]})
    return out


def tally(reactors: dict[str, set[str]], linked: dict[str, str]) -> tuple[dict, dict, int]:
    """{team or "even": {discord ids}} -> (votes by member, unlinked counts,
    people who picked more than one)."""
    picks: dict[str, set[str]] = {}
    for team, ids in reactors.items():
        for i in ids:
            picks.setdefault(i, set()).add(team)
    votes, unlinked, torn = {}, Counter(), 0
    for i, teams in picks.items():
        if len(teams) > 1:
            torn += 1
        elif i in linked:
            votes[linked[i]] = next(iter(teams))
        else:
            unlinked[next(iter(teams))] += 1
    return votes, dict(unlinked), torn


# ── Discord ───────────────────────────────────────────────────────────────────

def _client():
    import httpx
    from scripts.fetch_channel import load_env
    load_env()
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if not token:
        sys.exit("DISCORD_BOT_TOKEN is not set (run from ~/projects/nbn-api, which has the .env)")
    return httpx.Client(headers={"Authorization": f"Bot {token}"}, timeout=30)


def _reactors(client, channel: str, message: str, reaction: dict) -> set[str]:
    from urllib.parse import quote
    from fetch_discord_transactions import _get
    e = reaction["emoji"]
    emoji = f"{e['name']}:{e['id']}" if e.get("id") else e["name"]
    url = f"{API}/channels/{channel}/messages/{message}/reactions/{quote(emoji)}"
    ids: set[str] = set()
    # Super reactions are listed apart from ordinary ones (type 1).
    for kind in [0] + ([1] if (reaction.get("count_details") or {}).get("burst") else []):
        after = None
        while True:
            page = _get(client, url, limit=100, type=kind, **({"after": after} if after else {}))
            ids |= {u["id"] for u in page if not u.get("bot")}
            if len(page) < 100:
                break
            after = page[-1]["id"]
    return ids


def read_discord(extra: dict) -> dict:
    from fetch_discord_transactions import fetch_channel_history, find_matching_channels, resolve_guild_id
    from routers.auth import load_members
    from routers.discord_notify import _player_name
    from routers.players import load_ovr, load_player_bios
    from routers.txn.ledger import _load_transactions

    trades = [t for t in _load_transactions() if t.get("type") == "trade"]
    bios, ovrs = load_player_bios(), load_ovr()
    linked = {str(m["discord_id"]): name for name, m in load_members().items() if m.get("discord_id")}
    plan = {"made_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "records": {}, "unmatched": [], "repeats": [], "other_emoji": Counter(), "no_votes": 0, "torn": 0}
    with _client() as client:
        for ch in find_matching_channels(client, resolve_guild_id(client), "transactions"):
            print(f"#{ch['name']}")
            for m in sorted(fetch_channel_history(client, ch["id"]), key=lambda m: int(m["id"])):
                post = parse_post(m.get("content") or "")
                if not post:
                    continue
                day = m["timestamp"][:10]
                where = f"#{ch['name']} {day}: {(m['content'] or '')[:80]!r}"
                txn = match_trade(post, day, trades)
                if not txn:
                    plan["unmatched"].append(where)
                    continue
                if txn["id"] in plan["records"]:
                    plan["repeats"].append(where)
                    continue
                teams, reactors = {s["team"] for s in post["sides"]}, {}
                for r in m.get("reactions") or []:
                    e = r["emoji"]
                    choice = (emoji_team(e["name"], extra) if e.get("id")
                              else EVEN if e["name"].startswith(SCALES) else None)
                    if choice in teams or choice == EVEN:
                        reactors.setdefault(choice, set()).update(_reactors(client, ch["id"], m["id"], r))
                    else:
                        plan["other_emoji"][e["name"]] += r["count"]
                votes, unlinked, torn = tally(reactors, linked)
                plan["torn"] += torn
                if not votes and not unlinked:
                    plan["no_votes"] += 1
                    continue
                opened = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00"))
                plan["records"][txn["id"]] = {
                    "txn_id": txn["id"], "number": post["number"],
                    "league_year": season_for_date(txn["date"]),
                    "sides": build_sides(post, txn, bios, ovrs, lambda s, b: _player_name(s, b)),
                    "votes": {n: {"choice": c, "via": "reaction"} for n, c in sorted(votes.items())},
                    "unlinked": unlinked, "imported": True,
                    "opened_at": opened.isoformat(timespec="seconds"),
                    "closes_at": (opened + timedelta(days=7)).isoformat(timespec="seconds")}
    return plan


def report(plan: dict) -> None:
    recs = plan["records"].values()
    print(f"\n{len(recs)} trades with votes: {sum(len(r['votes']) for r in recs)} from linked members, "
          f"{sum(sum(r['unlinked'].values()) for r in recs)} from accounts that aren't linked")
    print(f"{plan['no_votes']} trades with no votes; {plan['torn']} people skipped for picking two choices")
    if plan["other_emoji"]:
        print("\nReactions that didn't count (is one of these a team's logo? rerun with --emoji name=TEAM):")
        for name, n in sorted(plan["other_emoji"].items(), key=lambda x: -x[1])[:40]:
            print(f"  {n:>4}  {name}")
    for title, rows in (("Posts not matched to one ledger trade", plan["unmatched"]),
                        ("Second posts for a trade already read", plan["repeats"])):
        if rows:
            print(f"\n{title} ({len(rows)}):")
            for r in rows:
                print("  " + r)


def merge(store: dict, records: dict) -> dict:
    """The store with the plan in it. A real vote outranks a reaction."""
    out = dict(store)
    for txn_id, rec in records.items():
        cast = {n: v for n, v in (store.get(txn_id) or {}).get("votes", {}).items() if v.get("via") != "reaction"}
        if txn_id in store and not store[txn_id].get("imported"):
            continue        # posted as a card: its buttons are the vote
        out[txn_id] = {**rec, "votes": {**rec["votes"], **cast}}
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="save the votes in the plan")
    ap.add_argument("--plan", type=Path, default=PLAN)
    ap.add_argument("--emoji", action="append", default=[], metavar="NAME=TEAM")
    args = ap.parse_args()
    if args.apply:
        from routers import trade_votes as tv
        if not args.plan.exists():
            sys.exit(f"No plan at {args.plan}. Run without --apply first, and read what it prints.")
        records = json.loads(args.plan.read_text())["records"]
        tv._save(merge(tv._load(), records))
        print(f"Saved {len(records)} trades to {tv.TRADE_VOTES_FILE}. See https://nbn.today/trades/")
        return
    extra = {}
    for pair in args.emoji:
        name, _, team = pair.partition("=")
        if team.upper() not in rt.TEAM_ALIASES:
            sys.exit(f"--emoji {pair}: {team!r} isn't a team")
        extra[name] = team.upper()
    plan = read_discord(extra)
    args.plan.write_text(json.dumps(plan, indent=1, ensure_ascii=False))
    report(plan)
    print(f"\nNothing saved yet. Plan: {args.plan}\nIf it looks right: venv/bin/python import_trade_votes.py --apply")


if __name__ == "__main__":
    main()
