"""What the front office notifications say.

One builder per message, and `EVENTS`, the list of what a team can choose from.
The settings page shows each option with an example, and the example is the
real builder called with made-up values. So what the page shows can't drift
from what Discord gets: change the wording here and both change.

A builder returns `{title, body, link, link_label, buttons}`. `body` uses
Discord's **bold** and [text](url) only, which the page renders too. Nothing
here reads a file or sends anything (`fo_notify` does both).
"""
from __future__ import annotations

from datetime import date as _date
from typing import Iterable, Optional

from .constants import TEAM_NAMES

GREEN, RED = 3, 4          # Discord button styles
STALE_MAX_PLAYERS = 5      # Discord takes at most 5 rows of buttons


def msg(title: str, body: str, link: Optional[str] = None, link_label: str = "Open on nbn.today",
        buttons: Optional[list[list[dict]]] = None) -> dict:
    return {"title": title, "body": body, "link": link, "link_label": link_label,
            "buttons": buttons or []}


def button(label: str, custom_id: str, style: int = GREEN) -> dict:
    return {"label": label, "custom_id": custom_id, "style": style}


def day(iso: str) -> str:
    """'Tue Jan 5'; anything that isn't a date is passed through."""
    try:
        d = _date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    return f"{d.strftime('%a')} {d.strftime('%b')} {d.day}"


def bullets(lines: Iterable[str], limit: int = 15) -> str:
    lines = list(lines)
    out = [f"• {x}" for x in lines[:limit]]
    if len(lines) > limit:
        out.append(f"and {len(lines) - limit} more")
    return "\n".join(out)


def _s(n: int) -> str:
    return "" if n == 1 else "s"


def _in_days(n: int) -> str:
    return "today" if n <= 0 else "tomorrow" if n == 1 else f"in {n} days"


# ── 1. Deadlines and decisions ────────────────────────────────────────────────

def trade_consent(team: str, parties: list[str], legs: str, proposed_by: str,
                  request_id: str, link: str, extension: str = "", changed: bool = False,
                  countered_by: str = "", version: int = 1, note: str = "") -> dict:
    # The buttons name the terms they were posted with, so one left over from
    # before a counter can't act on the new ones.
    target = request_id if version == 1 else f"{request_id}:{version}"
    after = ("the extension goes to the player, and if they agree the trade goes to the TRC for a vote"
             if extension else "it goes to the TRC for a vote")
    return msg(
        f"Trade needs {team}'s OK" + (" again" if changed else ""),
        (f"{countered_by} countered in the trade between {', '.join(parties)}. These are the new terms."
         if countered_by else f"The extension terms changed in the trade between {', '.join(parties)}." if changed
         else f"{proposed_by} proposed a trade between {', '.join(parties)}.")
        + f"\n\n{legs}\n\n" + (f"**Note from {countered_by or proposed_by}:** {note}\n\n" if note else "")
        + (f"{extension}\n\n" if extension else "") +
        f"**What the buttons do.** A click counts right away; there is no second step.\n"
        f"• **Consent** gives {team}'s OK. Once every team has consented, {after}.\n"
        f"• **Decline** withdraws the whole trade, for every team in it.\n"
        f"• To counter or talk it over, open the trade.\n"
        f"Anyone in {team}'s front office can click, as long as their Discord is linked to NBN.",
        link, "View the trade",
        [[button("Consent", f"fo:consent:{team}:{target}", GREEN),
          button("Decline", f"fo:decline:{team}:{target}", RED)]])


def offer_sheet_received(offering: str, player: str) -> dict:
    return msg(f"Offer sheet on {player}",
               f"{offering} signed your restricted free agent **{player}** to an offer sheet. "
               f"You have 48 hours to match it (§ 3.15).", "/transactions", "See the offer")


def offer_sheet_last_call(offering: str, player: str, deadline: str) -> dict:
    return msg(f"Last call to match on {player}",
               f"{offering}'s offer sheet for **{player}** is still waiting on you. "
               f"The last day to match is {day(deadline)}.", "/transactions", "See the offer")


def team_options_due(team: str, left: str, closes: str, names: list[str]) -> dict:
    return msg(f"{left} left on team options",
               f"Team options are due by the end of {day(closes)}. Still undecided:\n{bullets(names)}\n\n"
               f"Anything not exercised by then is declined automatically (§ 6.1).", f"/teams/{team}/", "Open your roster")


def team_option_declined(team: str, player: str, year: str, status: str) -> dict:
    return msg(f"{player}'s option was declined",
               f"**{player}**'s {year} team option wasn't exercised in its window, so it was declined "
               f"automatically. {player} becomes {status}.", f"/teams/{team}/", "Open your roster")


def qualifying_offers_due(team: str, days: int, names: list[str]) -> dict:
    return msg("Qualifying offers are due",
               f"The deadline is June 30 ({_in_days(days)}). No decision yet on:\n{bullets(names)}\n\n"
               f"Without a qualifying offer they become unrestricted free agents on July 1, "
               f"and you can't match offers for them (§ 3.1).", f"/teams/{team}/", "Open your roster")


def fa_holds_due(team: str, days: int, names: list[str]) -> dict:
    return msg("Free agent holds are about to expire",
               f"Opening night is {_in_days(days)}. You still hold rights to:\n{bullets(names)}\n\n"
               f"Anyone still unsigned on opening night is renounced automatically (§ 3.10).",
               f"/teams/{team}/", "Open your roster")


def fa_hold_renounced(team: str, player: str) -> dict:
    return msg(f"{player} was renounced",
               f"**{player}** was still an unsigned free agent hold on opening night, so your rights "
               f"were renounced automatically (§ 3.10).", f"/teams/{team}/", "Open your roster")


def roster_limit(team: str, problems: list[str]) -> dict:
    return msg("Check your roster limits",
               f"{bullets(problems)}\n\nThe limits are in § 2.1 and § 2.2 of the rulebook.",
               f"/teams/{team}/", "Open your roster")


def roster_minimum(team: str, players: int, need: int, since: str, strike: Optional[str],
                   days_paused: int = 0, paused_left: Optional[int] = None) -> dict:
    """`strike` is the next § 2.1 strike date, or None once all three have passed.
    `paused_left` is the days left on a clock a pending offer has paused."""
    short = need - players
    fix = f"Sign {short} player{_s(short)}"
    clock = f"Your clock started {day(since)}"
    if paused_left is not None:
        fix = (f"Your clock is **paused** while you have an offer or claim pending. If you don't get the player, "
               f"it starts again with **{paused_left} day{_s(paused_left)}** left before each member of your "
               f"front office gets an activity strike.")
    else:
        if days_paused:
            clock += f" and was paused for {days_paused} day{_s(days_paused)} while you had an offer or claim pending"
        fix += (f" before **{day(strike)}**, or each member of your front office gets an activity strike."
                if strike else " as soon as you can.")
    return msg(f"You're under the {need}-player minimum",
               f"You have {players} player{_s(players)} and need {need}. Two-way players don't count. "
               f"{clock}.\n\n{fix}\n\nThe rule is § 2.1 of the rulebook.",
               "/free-agency/", "Open free agency")


def trade_deadline(days: int, deadline: str) -> dict:
    return msg("Trade deadline " + _in_days(days),
               f"The trade deadline is {day(deadline)}. Trades need every team's consent and "
               f"a TRC vote, so leave time for both.", "/trade/", "Open the trade hub")


# ── 2. Replies to you ─────────────────────────────────────────────────────────

def trade_update(name: str, text: str, link: str) -> dict:
    return msg(f"Update on the {name}", text, link, "View the trade")


def fa_offer_update(player: str, text: str) -> dict:
    return msg(f"Your offer for {player}", text, "/free-agency", "Open free agency")


def extension_update(player: str, text: str) -> dict:
    return msg(f"{player}'s extension", text, "/extensions", "Open extensions")


def negotiation_message(title: str, author: str, link: str) -> dict:
    return msg("New negotiation message", f"{author} wrote in the **{title}** thread.", link, "Read and reply")


def negotiation_more(title: str, link: str) -> dict:
    return msg("New negotiation messages", f"There are more messages in the **{title}** thread.",
               link, "Read and reply")


def offer_sheet_result(retaining: str, player: str, matched: bool) -> dict:
    if matched:
        return msg(f"{retaining} matched your offer sheet",
                   f"{retaining} matched your offer sheet, so **{player}** stays there.", "/transactions", "See the transaction")
    return msg(f"{player} is yours",
               f"{retaining} did not match your offer sheet. **{player}** signs with you.",
               "/transactions", "See the transaction")


def waiver_claim(player: str, won: bool, claimed_by: Optional[str]) -> dict:
    text = (f"Your claim on **{player}** was awarded to you." if won
            else f"Your claim on **{player}** lost priority to {claimed_by}." if claimed_by
            else f"Your claim on **{player}** was not awarded.")
    return msg(f"Waiver claim: {player}", text, "/transactions", "See transactions")


# ── 3. Game day ───────────────────────────────────────────────────────────────

def matchup(team: str, game: dict) -> str:
    home = game["home_team"] == team
    return f"{'vs' if home else 'at'} {game['away_team'] if home else game['home_team']}"


def game_today(team: str, game: dict) -> dict:
    when = f" at {game['time_et']}m ET" if game.get("time_et") else ""
    who = f"{game['streamer']} is running it." if game.get("streamer") else "No streamer has claimed it yet."
    return msg(f"Game today: {matchup(team, game)}",
               f"{TEAM_NAMES[game['away_team']]} at {TEAM_NAMES[game['home_team']]}{when}. {who}",
               f"/preview/?date={game['date']}&away={game['away_team']}&home={game['home_team']}", "Game preview")


def lineup_problems(team: str, game: dict, problems: list[str]) -> dict:
    return msg(f"Check your lineup for today's game {matchup(team, game)}", bullets(problems),
               f"/teams/{team}/#coaching", "Open coaching settings")


def rotation_gap(team: str, gone: list[tuple[str, str, int]]) -> dict:
    """`gone` is (name, slot, minutes) for each player in the saved rotation
    who isn't on the roster. A starter's slot is his position."""
    lines = [f"**{name}** ({f'starting {slot}' if slot in STARTING_SLOTS else 'bench'}, {minutes} minutes)"
             for name, slot, minutes in gone]
    body = f"No longer on your roster, but still in your saved rotation:\n{bullets(lines)}\n"
    if any(slot in STARTING_SLOTS for _, slot, _ in gone):
        body += "Until you save a new one, the site shows your best available player in the open starting spot. "
    return msg("Your rotation needs an update", body + "Set new minutes so the streamer has a full lineup to enter.",
               f"/teams/{team}/#coaching", "Open coaching settings")


def game_live(team: str, away: str, home: str, stream_url: str) -> dict:
    g = {"away_team": away, "home_team": home}
    return msg("NBN is live", f"Your game {matchup(team, g)} is on tonight's stream.", stream_url, "Watch")


def final_score(field_name: str, field_value: str, link: str) -> dict:
    return msg(f"Final: {field_name}", field_value, link, "Box score")


def entered_in_2k(team: str, what: str, by: str) -> dict:
    return msg("Entered in 2K", f"Your {what} by {by}.", f"/teams/{team}/#coaching", "Open coaching settings")


# ── 4. Your players ───────────────────────────────────────────────────────────

def rating_lines(entries: list[dict]) -> list[str]:
    out = []
    for e in entries:
        ovr = e.get("ovr") or {}
        old, new = ovr.get("old"), ovr.get("new")
        bits = [f"{len(e['attributes'])} attribute{_s(len(e['attributes']))}"] if e.get("attributes") else []
        badges = sum(len(e.get(k) or []) for k in e if k.startswith("badges_"))
        if badges:
            bits.append(f"{badges} badge{_s(badges)}")
        if old is not None and new is not None and old != new:
            head = f"**{e['name']}** {old} → {new} ({new - old:+d})"
        else:
            head = f"**{e['name']}**, same overall"
        out.append(head + (f", {' and '.join(bits)} changed" if bits else ""))
    return out


def ratings_changed(entries: list[dict]) -> dict:
    n = len({e["slug"] for e in entries})
    return msg(f"2K ratings changed for {n} of your players" if n != 1 else "2K ratings changed for one of your players",
               bullets(rating_lines(entries)), "/ratings-changes", "All rating changes")


def injury_report(date: str, lines: list[str]) -> dict:
    return msg(f"Injury report, {day(date)}", bullets(lines), "/injuries", "Full injury report")


def player_award(lines: list[str]) -> dict:
    return msg(f"Award{_s(len(lines))} for your players", bullets(lines), "/awards/weekly/", "All winners")


def achievement(lines: list[str]) -> dict:
    return msg(f"New player achievement{_s(len(lines))}", bullets(lines, 5), "/stats/achievements/", "All achievements")


# ── 5. Market ─────────────────────────────────────────────────────────────────

def block_matches(lines: list[str]) -> dict:
    return msg("New on the trade block, and it fits what you want", bullets(lines, 10),
               "/trade/#market", "Open the market")


def watchlist(lines: list[str]) -> dict:
    return msg("Watchlist", bullets(lines), "/trade/#market", "Open the market")


def picks_changed(team: str, lines: list[str]) -> dict:
    return msg("Draft picks changed", bullets(lines), f"/teams/{team}/#draft", "Your picks")


def block_reminder(team: str, stale: list[tuple[str, str]], snooze_weeks: int) -> dict:
    """`stale` is [(player, "3 weeks")]. Two buttons per player, for the first five."""
    shown = stale[:STALE_MAX_PLAYERS]
    more = len(stale) - len(shown)
    rows = [[button(_clip(f"Remove {p}", 80), _clip(f"fo:block_remove:{team}:{p}", 100), RED),
             button(_clip(f"Keep {p}", 80), _clip(f"fo:block_keep:{team}:{p}", 100), GREEN)] for p, _ in shown]
    return msg("Still on the trade block?",
               f"These players have been listed a while:\n{bullets(f'**{p}**, {age}' for p, age in shown)}"
               + (f"\nand {more} more on the trade page" if more else "")
               + f"\n\n**What the buttons do.** A click changes your block right away.\n"
                 f"• **Remove** takes that player off {team}'s trade block.\n"
                 f"• **Keep** leaves them listed, and we ask again in {snooze_weeks} weeks.\n"
                 f"Anyone in {team}'s front office can click, as long as their Discord is linked to NBN.",
               "/trade/#desk", "Open your trade desk", rows)


def _clip(text: str, limit: int) -> str:
    return text[:limit]


# ── The list ──────────────────────────────────────────────────────────────────

GROUPS = [
    {"id": "deadlines", "label": "Deadlines and decisions"},
    {"id": "replies", "label": "Replies to you"},
    {"id": "gameday", "label": "Game day"},
    {"id": "players", "label": "Your players"},
    {"id": "market", "label": "Trade market"},
]

LEVELS = ("off", "post", "ping")
STARTING_SLOTS = ("PG", "SG", "SF", "PF", "C")

_GAME = {"date": "2027-01-05", "time_et": "8:00p"}


def _other(team: str, *not_these: str) -> str:
    return next(t for t in ("BOS", "DEN", "NYK", "MIA") if t != team and t not in not_these)


def _game(team: str) -> dict:
    return {**_GAME, "home_team": team, "away_team": _other(team), "streamer": "Alex"}


def _ex_trade(team):
    o = _other(team)
    return trade_consent(team, [team, o], f"**{o} → {team}**: Sample Player\n**{team} → {o}**: 2028 R1 ({team})",
                         "Alex", "example", "/trade/")


def _ex_final(team):
    g = _game(team)
    return final_score(f"{team} 112 – {g['away_team']} 104",
                       f"Sample Player 31 pts, 8 reb · Other Player 27 pts, 9 ast\n{team} 20-11 · {g['away_team']} 18-13",
                       "/boxscores/")


# (id, group, label, default level, example builder). The id is what is stored
# in fo-notifications.json: never rename one.
_EVENTS = [
    ("trade_consent", "deadlines", "Trade needs your OK", _ex_trade),
    ("offer_sheet", "deadlines", "Offer sheet on your player",
     lambda t: offer_sheet_received(_other(t), "Sample Player")),
    ("team_options", "deadlines", "Team options due",
     lambda t: team_options_due(t, "24 hours", "2027-06-30", ["Sample Player (27-28)"])),
    ("qualifying_offers", "deadlines", "Qualifying offers due",
     lambda t: qualifying_offers_due(t, 7, ["Sample Player"])),
    ("fa_holds", "deadlines", "Free agent holds expiring", lambda t: fa_holds_due(t, 7, ["Sample Player"])),
    ("roster_minimum", "deadlines", "Under the roster minimum",
     lambda t: roster_minimum(t, 13, 14, "2026-12-27", "2027-01-03")),
    ("roster_limit", "deadlines", "Roster limits",
     lambda t: roster_limit(t, ["16 players on the roster. The most allowed is 15."])),
    ("rotation_gap", "deadlines", "Rotation player left your team",
     lambda t: rotation_gap(t, [("Sample Player", "PG", 32)])),
    ("trade_deadline", "deadlines", "Trade deadline", lambda t: trade_deadline(3, "2027-02-04")),

    ("trade_updates", "replies", "Trade updates",
     lambda t: trade_update(f"{t} ⇄ {_other(t)} trade",
                            "The TRC approved the trade. It goes through once the committee head finalizes it.", "/trade/")),
    ("fa_offers", "replies", "Free agent offers",
     lambda t: fa_offer_update("Sample Player", "Sent back: the agent wants a third year.")),
    ("extensions", "replies", "Extensions",
     lambda t: extension_update("Sample Player", "Voting closed: accepted.")),
    ("negotiation", "replies", "Negotiation messages",
     lambda t: negotiation_message("Sample Player offer", "Alex", "/free-agency")),
    ("offer_sheet_result", "replies", "Your offer sheet's result",
     lambda t: offer_sheet_result(_other(t), "Sample Player", False)),
    ("waiver_claims", "replies", "Waiver claims", lambda t: waiver_claim("Sample Player", True, t)),

    ("game_today", "gameday", "Game today", lambda t: game_today(t, _game(t))),
    ("lineup", "gameday", "Lineup problems",
     lambda t: lineup_problems(t, _game(t), ["Sample Player is set for 32 minutes but is out (sprained ankle)."])),
    ("game_live", "gameday", "Your game is live",
     lambda t: game_live(t, _other(t), t, "https://nbn.today")),
    ("final_score", "gameday", "Final score", _ex_final),
    ("entered_2k", "gameday", "Settings entered in 2K",
     lambda t: entered_in_2k(t, "coaching settings were entered in 2K", "Alex")),

    ("ratings", "players", "2K rating changes",
     lambda t: ratings_changed([{"slug": "a", "name": "Sample Player", "ovr": {"old": 81, "new": 83},
                                 "attributes": [1, 2, 3, 4]}])),
    ("injuries", "players", "Injuries",
     lambda t: injury_report("2027-01-05", ["**Sample Player** is out: sprained ankle, 1-2 weeks"])),
    ("awards", "players", "Player of the Week and Month",
     lambda t: player_award(["**Sample Player**, Player of the Week, week 11: 29 pts, 8 reb, 7 ast, 3-0"])),
    ("achievements", "players", "Achievements",
     lambda t: achievement(["**Sample Player** reached 10,000 points"])),

    ("block_matches", "market", "Trade block matches",
     lambda t: block_matches([f"**Sample Player** ({_other(t)}), C, 24 years old, shopping"])),
    ("watchlist", "market", "Watchlist",
     lambda t: watchlist([f"**Sample Player** was waived by {_other(t)}"])),
    ("picks", "market", "Draft pick changes",
     lambda t: picks_changed(t, [f"**2028 1st ({_other(t)})**: {_other(t)} → {t}"])),
    ("block_reminder", "market", "Trade block reminder",
     lambda t: block_reminder(t, [("Sample Player", "3 weeks")], 2)),
]

_DEFAULT = {"deadlines": "post", "replies": "post", "gameday": "off", "players": "off", "market": "off"}
_DEFAULT_FOR = {"roster_minimum": "ping"}      # it costs a strike, so it pings unless a team says not to

EVENTS = {eid: {"id": eid, "group": group, "label": label, "default": _DEFAULT_FOR.get(eid, _DEFAULT[group]), "example": example}
          for eid, group, label, example in _EVENTS}
