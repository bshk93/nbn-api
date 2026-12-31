"""One-time: move the tradeblock channel's old posts onto the site, then clear them.

GMs used to type their blocks into the tradeblock channel by hand. The live
board (routers/tradeblock_board.py) replaced that, and it shows only what is on
the site. This reads every old post, puts any player it lists who isn't on his
team's block there (as Listening, with the GM's note), and deletes the posts.

Two steps, so a person reads the result before anything changes:

    cd ~/projects/nbn-api
    venv/bin/python clear_tradeblock_posts.py            # reads Discord, prints and saves the plan, changes nothing
    venv/bin/python clear_tradeblock_posts.py --apply    # does what the plan says

The plan is ~/tradeblock-posts-plan.json. It keeps the text of every post, so
it is also the only copy once they are deleted.

Rules:
* A post speaks for the teams its author's linked account has a role on. If
  the account isn't linked, for the team named on its first line. If neither, nothing
  is added: rerun with --author "Their Name=TEAM".
* Only players on that team's roster now are added. A traded player, or
  another team's player the GM was asking about, is not.
* "Not available", "off limits", "keeping" and a crossed-out name are not
  listings. Nor is a player the site has as off limits.
* The newest post naming a player decides. --since YYYY-MM-DD ignores older
  posts when adding (they are still deleted), --skip "Player Name" leaves one off.
* The live board's own messages and pinned messages are never deleted, and
  neither is anything posted after the plan was made.
* --apply also takes picks a team no longer holds off every block.

The bot needs Read Message History and Manage Messages in the channel.
Safe to rerun: a player already listed is left as he is.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import resolve_discord_trades as rt

PLAN = Path.home() / "tradeblock-posts-plan.json"
TEXT_TYPES = (0, 19)            # a plain message and a reply
NOT_LISTED = re.compile(
    r"(?i)\b(?:untouchables?|off[ -]limits|off the (?:trade ?)?(?:block|table)|no longer|unavailable|keep(?:ing|ers?)|"
    r"not (?:available|trading|moving|for sale|on the (?:trade ?)?block|going anywhere|shopping)|"
    r"(?:wont|will not|dont want to|isnt|arent) (?:be )?(?:trad|mov|sell|available)\w*)\b")
NOTE_MAX = 200


# ── Reading a post ────────────────────────────────────────────────────────────

def _plain(s: str) -> str:
    return re.sub(r"['’.]", "", s)


def named_teams(content: str) -> set[str]:
    """Teams on the first line that has any text."""
    first = next((ln for ln in (content or "").splitlines() if ln.strip()), "")
    return {rt._alias_to_abbr[m.lower()] for m in re.findall(rf"(?i)\b({rt._alias_pattern})\b", first)}


def _pattern(name: str) -> re.Pattern:
    return re.compile(rf"(?i)(?<![\w-]){re.escape(name)}(?![\w-])")


def read_post(content: str, roster: dict[str, str], everyone: list[str]) -> tuple[dict[str, dict], set[str]]:
    """({slug: {"note", "by"}}, slugs named as not available).

    `roster` is {slug: display name} for the author's teams, `everyone` all the
    league's display names: another team's "Jalen Green" is read as him first,
    so he is never taken for this team's Green."""
    listed: dict[str, dict] = {}
    refused: set[str] = set()
    own = {_plain(n).casefold(): s for s, n in roster.items()}
    names = sorted({_plain(n) for n in [*everyone, *roster.values()] if n}, key=len, reverse=True)
    full = re.compile(r"(?i)(?<![\w-])(" + "|".join(map(re.escape, names)) + r")(?![\w-])") if names else None
    lasts: dict[str, list[str]] = {}
    for slug, name in roster.items():
        words = [w for w in _plain(name).split() if w.lower() not in ("jr", "sr", "ii", "iii", "iv")]
        if len(words) > 1 and len(words[-1]) > 2:
            lasts.setdefault(words[-1], []).append(slug)
    heading_no = False
    for raw in (content or "").splitlines():
        struck = " ".join(re.findall(r"~~(.+?)~~", raw))
        line = _plain(re.sub(r"[*_`|]|^\s*(?:>|#+)\s?", "", re.sub(r"~~.+?~~", " ", raw)))
        if not line.strip() and not struck:
            heading_no = False
            continue
        hits: list[tuple[str, int, int, str]] = []
        for text, crossed in ((line, False), (_plain(struck), True)):
            found, rest = [], text
            for m in full.finditer(text) if full else ():
                rest = rest[:m.start()] + "\0" * (m.end() - m.start()) + rest[m.end():]
                if (slug := own.get(m[1].casefold())):
                    found.append((slug, m.start(), m.end(), "full name"))
            for last, slugs in lasts.items():
                # As written, capital and all: "white" and "young" are words.
                m = re.search(rf"(?<![\w-]){re.escape(last)}(?![\w-])", rest)
                if m and len(slugs) == 1 and slugs[0] not in {f[0] for f in found}:
                    found.append((slugs[0], m.start(), m.end(), "last name only"))
            if crossed:
                refused |= {f[0] for f in found}
            else:
                hits = found
        no = bool(NOT_LISTED.search(line))      # apostrophes are already out
        if not hits:
            # "Untouchable:" on a line of its own covers the lines under it.
            heading_no = no
            continue
        # What follows a player alone on his line is the GM's note about him.
        note = ""
        if len(hits) == 1:
            tail = re.match(r"(?:\s+(?:Jr|Sr|II|III|IV)\b)?\s*(?:[-–—:,]+\s*(.+)|\((.+?)\)\s*$)", line[hits[0][2]:])
            if tail:
                note = " ".join((tail[1] or tail[2]).split())[:NOTE_MAX]
        for slug, _, _, by in hits:
            if no or heading_no:
                refused.add(slug)
            else:
                listed[slug] = {"note": note, "by": by}
    return {s: v for s, v in listed.items() if s not in refused}, refused


# ── The plan ──────────────────────────────────────────────────────────────────

def is_board(msg: dict, board_ids: set[str]) -> bool:
    """The live board, by its saved ids and by its title in case those were
    lost, the how-to (`tradeblock_howto.py`), or one of the bot's 24-hour
    posts (`tradeblock_alerts.py`)."""
    from routers.tradeblock_alerts import TITLES
    from routers.tradeblock_howto import TITLE
    return msg["id"] in board_ids or (bool((msg.get("author") or {}).get("bot")) and any(
        (e.get("title") or "").split(" · ")[0] in ("Tradeblock", TITLE)
        or (e.get("title") or "").endswith(tuple(TITLES.values())) for e in msg.get("embeds") or []))


def build_plan(messages: list[dict], board_ids: set[str], blocks: dict, rosters: dict[str, dict[str, str]],
               everyone: list[str], teams_of: dict[str, set[str]], since: str = "",
               skip: frozenset = frozenset()) -> dict:
    """`messages` as Discord gives them. `teams_of` is {Discord id or shown
    name: teams}."""
    from routers.players import _block_key
    on = {t: {_block_key(e.get("player")) for e in b["players"]} for t, b in blocks.items()}
    off = {t: {_block_key(e.get("player")) for e in b["off_limits"]["players"]} for t, b in blocks.items()}
    posts, delete, kept, decided = [], [], [], set()
    adds, already, refused_names = [], [], []
    for m in sorted(messages, key=lambda m: int(m["id"]), reverse=True):    # newest first
        author = m.get("author") or {}
        who = author.get("global_name") or author.get("username") or "?"
        if is_board(m, board_ids) or m.get("pinned"):
            kept.append({"id": m["id"], "why": "live board" if is_board(m, board_ids) else "pinned"})
            continue
        delete.append(m["id"])
        if author.get("bot") or m.get("type", 0) not in TEXT_TYPES:
            continue            # the site's own old posts came from the site
        day, content = m["timestamp"][:10], m.get("content") or ""
        teams = teams_of.get(who) or teams_of.get(str(author.get("id"))) or named_teams(content)
        post = {"id": m["id"], "date": day, "author": who, "teams": sorted(teams), "content": content,
                "attachments": len(m.get("attachments") or []), "read": [],
                "picks": bool(rt.PICK_RE.search(content))}
        posts.append(post)
        roster = {s: n for t in teams for s, n in rosters.get(t, {}).items()}
        listed, no = read_post(content, roster, everyone)
        for slug in [*listed, *no]:
            team = next(t for t in sorted(teams) if slug in rosters.get(t, {}))
            name, key = roster[slug], _block_key(roster[slug])
            post["read"].append(name)
            if (team, slug) in decided or day < since:
                continue
            decided.add((team, slug))
            row = {"team": team, "slug": slug, "player": name, "date": day, "author": who}
            if slug in no or key in off.get(team, ()) or key in skip:
                refused_names.append({**row, "why": "the post says he isn't available" if slug in no
                                      else "off limits on the site" if key in off.get(team, ()) else "--skip"})
            elif key in on.get(team, ()):
                already.append(row)
            else:
                adds.append({**row, "notes": listed[slug]["note"], "by": listed[slug]["by"]})
    return {"add": sorted(adds, key=lambda a: (a["team"], a["player"])), "already": already,
            "not_added": refused_names, "delete": delete, "kept": kept, "posts": posts}


def report(plan: dict) -> None:
    print(f"\nTO ADD TO THE SITE ({len(plan['add'])})")
    for a in plan["add"]:
        print(f"  {a['team']}  {a['player']}  (posted {a['date']} by {a['author']}"
              + (", LAST NAME ONLY, check him" if a["by"] != "full name" else "") + ")"
              + (f"\n        note: {a['notes']}" if a["notes"] else ""))
    print(f"\nAlready on the site: {len(plan['already'])}")
    if plan["not_added"]:
        print(f"\nNamed but not added ({len(plan['not_added'])})")
        for a in plan["not_added"]:
            print(f"  {a['team']}  {a['player']}: {a['why']} ({a['date']})")
    unread = [p for p in plan["posts"] if not p["read"]]
    print(f"\nPOSTS NOTHING WAS READ FROM ({len(unread)}): chatter, players since moved, or something to add by hand")
    for p in unread:
        extra = [*([] if p["teams"] else ["no team known: --author"]), *(["has an image"] if p["attachments"] else [])]
        print(f"  {p['date']} {p['author']} [{', '.join(p['teams']) or '?'}]" + (f" ({'; '.join(extra)})" if extra else ""))
        for ln in p["content"].splitlines():
            print(f"      {ln}")
    picks = [p for p in plan["posts"] if p["picks"] and p["read"]]
    if picks:
        print(f"\nPosts that also mention picks, which are never added ({len(picks)})")
        for p in picks:
            print(f"  {p['date']} {p['author']}: {' / '.join(ln for ln in p['content'].splitlines() if rt.PICK_RE.search(ln))}")
    n = {w: sum(k["why"] == w for k in plan["kept"]) for w in ("live board", "pinned")}
    print(f"\nTO DELETE: {len(plan['delete'])} messages. Kept: {n['live board']} of the live board, {n['pinned']} pinned.")
    if not n["live board"]:
        print("  The live board isn't up yet (it posts within a minute of the API starting), so the channel would be empty until it is.")


# ── Doing it ──────────────────────────────────────────────────────────────────

def _rosters(bios: dict) -> dict[str, dict[str, str]]:
    from routers.constants import DATA_DIR, VALID_TEAMS
    from routers.players import _display_name
    from routers.storage import read_csv
    out = {}
    for t in VALID_TEAMS:
        path = DATA_DIR / f"{t.lower()}-roster.csv"
        rows = read_csv(path)[1] if path.exists() else []
        slugs = [(r.get("SLUG") or "").strip() for r in rows]
        out[t] = {s: _display_name(bios[s].get("name", "")) for s in slugs if s in bios}
    return out


def update_site(adds: list[dict], rosters: dict[str, dict[str, str]]) -> tuple[list[dict], list[tuple[str, dict]]]:
    """List the plan's players and drop picks nobody holds, in one save.
    (added, [(team, pick)]). Checked again here: a plan can be hours old."""
    from routers import roster_picks as rp
    from routers.players import _block_key, drop_dealt_picks
    from routers.tradeblock_board import _pick_claims
    claims = _pick_claims()
    added, dropped = [], []
    with rp.trading_block_lock:
        data = rp.load_trading_block()
        for a in adds:
            block = rp._normalize_team_block(data.get(a["team"], []))
            taken = {_block_key(e.get("player")) for e in [*block["players"], *block["off_limits"]["players"]]}
            if a["slug"] not in rosters.get(a["team"], {}) or _block_key(a["player"]) in taken:
                continue
            block["players"].append(rp._carry_block_fields(
                {"player": a["player"], "notes": a["notes"], "stance": rp.DEFAULT_STANCE}, None))
            data[a["team"]] = block
            added.append(a)
        for team in list(data):
            block = rp._normalize_team_block(data[team])
            gone = drop_dealt_picks(team, block, claims)
            if gone:
                data[team] = block
                dropped += [(team, p) for p in gone]
        if added or dropped:
            rp.save_trading_block(data)
    return added, dropped


def board_ids() -> set[str]:
    from routers import tradeblock_board as tb
    from routers.storage import _load_json
    state = _load_json(tb.BOARD_FILE, {})
    return {str(m["id"]) for m in [*(state.get("messages") or {}).values(), *(state.get("stale") or [])]}


def delete_posts(channel: str, ids: list[str], call, pause: float = 1.0) -> dict:
    """Delete what the plan listed, oldest first, the live board never."""
    from routers.fo_channels import DiscordError
    done = {"deleted": 0, "gone": 0, "refused": 0}
    for i, mid in enumerate(sorted(ids, key=int), 1):
        if mid in board_ids():
            continue
        try:
            call("DELETE", f"/channels/{channel}/messages/{mid}")
            done["deleted"] += 1
        except DiscordError as exc:
            if exc.status == 404:
                done["gone"] += 1
            elif exc.code == 50021:         # a system message Discord won't delete
                done["refused"] += 1
            elif exc.status == 403:
                sys.exit(f"Discord refused. Give the bot Manage Messages in the channel, then rerun with --apply. "
                         f"So far: {done}")
            else:
                raise
        if i % 50 == 0:
            print(f"  {i} of {len(ids)}")
        time.sleep(pause)
    return done


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="do what the plan says: add the players, delete the posts")
    ap.add_argument("--plan", type=Path, default=PLAN)
    ap.add_argument("--since", default="", metavar="YYYY-MM-DD", help="add nobody from posts older than this")
    ap.add_argument("--skip", action="append", default=[], metavar="PLAYER")
    ap.add_argument("--author", action="append", default=[], metavar="NAME=TEAM")
    args = ap.parse_args()

    from scripts.fetch_channel import load_env
    load_env()                  # before the routers, which read the token as they load
    from routers import tradeblock_board as tb
    from routers.players import _block_key, load_player_bios
    channel = tb.DISCORD_TRADEBLOCK_CHANNEL
    if not tb.transport.configured(channel):
        sys.exit("DISCORD_TRADEBLOCK_CHANNEL or DISCORD_BOT_TOKEN is not set (run from ~/projects/nbn-api, which has the .env)")
    bios = load_player_bios()
    rosters = _rosters(bios)

    if args.apply:
        if args.since or args.skip or args.author:
            sys.exit("--since, --skip and --author go on the first run: they change the plan --apply follows.")
        if not args.plan.exists():
            sys.exit(f"No plan at {args.plan}. Run without --apply first, and read what it prints.")
        plan = json.loads(args.plan.read_text())
        if plan["channel"] != channel:
            sys.exit("That plan is for another channel. Run without --apply again.")
        added, dropped = update_site(plan["add"], rosters)
        print(f"Added {len(added)} of {len(plan['add'])} players to the site.")
        for team, p in dropped:
            print(f"Took {p['year']} {p['round']} ({p.get('team')}) off {team}'s block: not theirs any more.")
        print(f"Deleting {len(plan['delete'])} messages, about one a second.")
        print(f"Done: {delete_posts(channel, plan['delete'], tb._call)}")
        return

    import httpx
    from fetch_discord_transactions import fetch_channel_history
    from routers.auth import load_members
    from routers.constants import VALID_TEAMS
    from routers.players import _display_name
    from routers.roster_picks import load_trading_block
    teams_of = {str(m["discord_id"]): {r.upper() for r in m.get("roles") or []} & VALID_TEAMS
                for m in load_members().values() if m.get("discord_id")}
    for pair in args.author:
        name, _, team = pair.rpartition("=")
        if not name or team.upper() not in VALID_TEAMS:
            sys.exit(f"--author {pair}: expected NAME=TEAM")
        teams_of[name] = {team.upper()}
    with httpx.Client(headers={"Authorization": f"Bot {tb.transport.DISCORD_BOT_TOKEN}"}, timeout=30) as client:
        messages = fetch_channel_history(client, channel)
    plan = build_plan(messages, board_ids(), load_trading_block(), rosters,
                      [_display_name(b.get("name", "")) for b in bios.values()], teams_of,
                      since=args.since, skip=frozenset(map(_block_key, args.skip)))
    args.plan.write_text(json.dumps({"channel": channel, **plan}, indent=1, ensure_ascii=False))
    report(plan)
    print(f"\nNothing changed yet. Plan: {args.plan}\nIf it looks right: venv/bin/python clear_tradeblock_posts.py --apply")


if __name__ == "__main__":
    main()
