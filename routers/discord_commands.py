"""The one table of NBN's Discord commands.

Every command is defined once, in COMMANDS below: its Discord definition (name,
description, options), the help line, and the function that answers it.
`register_discord_commands.py` sends `discord_definitions()` to Discord,
`dispatch()` answers an invocation, `autocomplete()` answers a keystroke, and
`help_response()` is built from the same rows. Before this table the three
were kept by hand in three files and nothing checked they agreed;
`tests/test_discord_commands.py` now checks every row has a handler and help.

Options carry two keys Discord never sees:

* `auto` names an autocomplete source (`player`, `team`, `season`,
  `leader_season`, `member`, `result_date`). The registered option gets
  `autocomplete: true`; typing still works without picking a suggestion.
* `mine` on a team option makes it optional: left out, it means the team of
  the front office thread the command was used in, else the invoker's own
  team (their linked member's team role).

Team arguments take an abbreviation, a city or a nickname (`houston`,
`rockets`), resolved once here so no handler parses a team itself.
"""
from __future__ import annotations

from difflib import get_close_matches
from typing import Callable, Optional

from .constants import TEAM_NAMES
from . import discord as d
from . import discord_league as L

STRING, INTEGER, BOOLEAN, USER = 3, 4, 5, 6
SUB_COMMAND = 1
USER_COMMAND = 2   # a right-click "Apps" entry on a user, no options

AUTOCOMPLETE_LIMIT = 25


class Bad(Exception):
    """A user error: answered privately with the message."""


# ── Option builders ──────────────────────────────────────────────────────────

def opt(name, description, type=STRING, required=False, **extra) -> dict:
    o = {"name": name, "description": description, "type": type, "required": required}
    o.update(extra)
    return o


def player_opt(name="player", description="Player name, e.g. Kevin Durant", required=True):
    return opt(name, description, required=required, auto="player")


def team_opt(name="team", description="Team, e.g. HOU or Rockets", required=False, mine=False):
    if mine:
        description = "Team (default: yours)"
    return opt(name, description, required=required, auto="team", mine=mine)


def season_opt(description="Season, e.g. 25-26 (default: latest)"):
    return opt("season", description, auto="season")


STAT_CHOICES = [{"name": n, "value": v} for v, n in d.LEADER_STATS.items()]
HIGH_CHOICES = [{"name": n, "value": v} for v, n in L.HIGH_CATS.items()]
AWARD_CHOICES = [{"name": n, "value": k} for k, n in L.AWARDS.items()]
RANGE_CHOICES = [{"name": n.capitalize(), "value": k} for k, n in L.SHARE_RANGES.items()]


# ── Invocation context ───────────────────────────────────────────────────────

class Ctx:
    def __init__(self, opts: list[dict], spec_opts: list[dict], invoker: dict,
                 channel_id: str = "", target_id: str = ""):
        self.values = {o["name"]: o.get("value") for o in opts}
        self.spec = {o["name"]: o for o in spec_opts}
        self.invoker = invoker
        self.channel_id = channel_id
        self.target_id = target_id

    def s(self, name: str) -> str:
        v = self.values.get(name)
        return "" if v is None else str(v).strip()

    def flag(self, name: str) -> bool:
        return bool(self.values.get(name))

    def team(self, name: str = "team") -> str:
        raw = self.s(name)
        if raw:
            return resolve_team(raw)
        if self.spec.get(name, {}).get("mine"):
            mine = thread_team(self.channel_id) or invoker_team(self.invoker)
            if mine:
                return mine
            raise Bad("Pick a team: you aren't linked to one, so there's no default.")
        return ""


def resolve_team(raw: str) -> str:
    q = raw.strip().upper()
    if q in TEAM_NAMES:
        return q
    low = raw.strip().lower()
    hits = [t for t, n in TEAM_NAMES.items()
            if low == n.lower() or low in n.lower().split() or n.lower().startswith(low)
            or low == n.lower().split()[-1]]
    if len(hits) == 1:
        return hits[0]
    names = {n.lower(): t for t, n in TEAM_NAMES.items()}
    close = get_close_matches(low, list(names), n=3, cutoff=0.6)
    if len(close) == 1:
        return names[close[0]]
    hint = f" Did you mean {', '.join(names[c] for c in close)}?" if close else ""
    raise Bad(f"Unknown team **{raw}**.{hint}")


def thread_team(channel_id: str) -> Optional[str]:
    """The team whose front office thread this is, if it is one."""
    if not channel_id:
        return None
    try:
        from . import fo_channels
        data = fo_channels.load()
        for team in TEAM_NAMES:
            if (fo_channels._entry(team, data).get("id") or "") == str(channel_id):
                return team
    except Exception:
        d.logger.exception("thread_team lookup failed")
    return None


def invoker_team(invoker: dict) -> Optional[str]:
    from .auth import load_members
    name = d.member_by_discord_id(invoker.get("id", ""))
    if not name:
        return None
    return L._team_of(load_members().get(name) or {})


# ── The table ────────────────────────────────────────────────────────────────
# Each row: Discord fields + `help` (the /help line's argument summary and
# text) + `run(ctx) -> response`. A group row has `subs` instead of `run`.

def _member_of_target(ctx: Ctx) -> Optional[str]:
    return d.member_by_discord_id(ctx.target_id or ctx.s("user") or ctx.invoker.get("id", ""))


COMMANDS: list[dict] = [
    {"name": "help", "description": "List all NBN bot commands",
     "section": "Help", "help": "every command",
     "run": lambda c: help_response()},

    # Players
    {"name": "player", "description": "A player's stats, honors, ratings, contract and game log",
     "section": "Players", "subs": [
        {"name": "stats", "description": "Season-by-season averages (regular season + playoffs)",
         "options": [player_opt()], "help": "season-by-season averages",
         "run": lambda c: d.stats_response(c.s("player"))},
        {"name": "career", "description": "Career totals and averages",
         "options": [player_opt()], "help": "career totals and averages",
         "run": lambda c: d.career_response(c.s("player"))},
        {"name": "awards", "description": "Rings, MVPs, All-NBN, All-Star and more",
         "options": [player_opt()], "help": "rings, MVPs, All-NBN, All-Star…",
         "run": lambda c: d.awards_response(c.s("player"))},
        {"name": "ratings", "description": "NBA 2K attribute ratings",
         "options": [player_opt()], "help": "2K attribute ratings",
         "run": lambda c: d.ratings_response(c.s("player"))},
        {"name": "contract", "description": "Salary by season, options and the hold after",
         "options": [player_opt()], "help": "salary by season and options",
         "run": lambda c: L.contract_response(c.s("player"))},
        {"name": "log", "description": "A player's most recent games",
         "options": [player_opt(), opt("games", "How many games (default 10, max 20)", INTEGER,
                                       min_value=1, max_value=20)],
         "help": "last 10 games (or `games`)",
         "run": lambda c: L.log_response(c.s("player"), c.s("games"))},
    ]},
    {"name": "compare", "description": "Two players' averages side by side",
     "section": "Players", "help": "`player1 player2 [season]` side-by-side averages",
     "options": [player_opt("player1", "First player"), player_opt("player2", "Second player"),
                 opt("season", "Season, e.g. 25-26 (default: career)", auto="season")],
     "run": lambda c: d.compare_response(c.s("player1"), c.s("player2"), c.s("season"))},
    {"name": "highs", "description": "Single-game records, for the league, a team or a player",
     "section": "Players", "help": "`[stat] [player] [team] [season] [playoffs]` single-game records",
     "options": [opt("stat", "Category (default Points)", choices=HIGH_CHOICES),
                 player_opt(required=False, description="Only this player"),
                 team_opt(description="Only this team"),
                 opt("season", "Season, or All-time (default)", auto="leader_season"),
                 opt("playoffs", "Playoff games instead", BOOLEAN)],
     "run": lambda c: L.highs_response(c.s("stat"), c.s("player"), c.team(), c.s("season"),
                                       c.flag("playoffs"))},

    # Teams
    {"name": "team", "description": "A team's roster, stats, ratings, picks, block and share price",
     "section": "Teams", "subs": [
        {"name": "roster", "description": "Depth chart with salaries and payroll",
         "options": [team_opt(mine=True)], "help": "depth chart, salaries, payroll",
         "run": lambda c: d.roster_response(c.team())},
        {"name": "stats", "description": "A team-season's per-game stats",
         "options": [team_opt(mine=True), season_opt()], "help": "`[season]` per-game stats",
         "run": lambda c: d.team_response(c.team(), c.s("season"))},
        {"name": "ratings", "description": "Average 2K attributes of the top 8, with league rank",
         "options": [team_opt(mine=True)], "help": "2K attributes of the top 8, league rank",
         "run": lambda c: d.team_ratings_response(c.team())},
        {"name": "picks", "description": "Every draft pick the team holds any part of",
         "options": [team_opt(mine=True)], "help": "draft picks, with protections and swaps",
         "run": lambda c: L.picks_response(c.team())},
        {"name": "block", "description": "The team's trading block and what it's after",
         "options": [team_opt(mine=True)], "help": "trading block and motive",
         "run": lambda c: L.block_response(c.team())},
        {"name": "shares", "description": "Chart of the franchise share price from /finances",
         "options": [team_opt(mine=True), opt("range", "This season (default), 30 days or all-time",
                                              choices=RANGE_CHOICES)],
         "help": "`[range]` share price chart",
         "run": lambda c: L.shares_response(c.team(), c.s("range"))},
    ]},
    {"name": "lineups", "description": "Both teams' starting fives (and their next meeting)",
     "section": "Teams", "help": "`team1 team2` both starting fives",
     "options": [team_opt("team1", "First team", required=True),
                 team_opt("team2", "Second team", required=True)],
     "run": lambda c: d.lineups_response(c.team("team1"), c.team("team2"))},
    {"name": "h2h", "description": "All-time head-to-head between two teams",
     "section": "Teams", "help": "`team1 team2` all-time head-to-head",
     "options": [team_opt("team1", "First team", required=True),
                 team_opt("team2", "Second team", required=True)],
     "run": lambda c: d.h2h_response(c.team("team1"), c.team("team2"))},
    {"name": "playoff-series", "description": "A playoff series: result, games and leaders",
     "section": "Teams", "help": "`year team1 team2` series result, games, leaders",
     "options": [opt("year", "Season, e.g. 25-26 or 2026", required=True, auto="season"),
                 team_opt("team1", "First team", required=True),
                 team_opt("team2", "Second team", required=True)],
     "run": lambda c: d.playoff_series_response(c.s("year"), c.team("team1"), c.team("team2"))},

    # League
    {"name": "tonight", "description": "Tonight's games: times, lines and streams",
     "section": "League", "help": "tonight's slate, lines and streams",
     "run": lambda c: L.tonight_response()},
    {"name": "scores", "description": "Results and top performers from a game day",
     "section": "League", "help": "`[date]` results (default: the latest)",
     "options": [opt("date", "Game day, e.g. 2026-12-27 (default: latest)", auto="result_date")],
     "run": lambda c: L.scores_response(c.s("date"))},
    {"name": "standings", "description": "Conference standings, with streaks and playoff odds",
     "section": "League", "help": "`[season]` standings, streaks, playoff odds",
     "options": [season_opt()],
     "run": lambda c: d.standings_response(c.s("season"))},
    {"name": "leaders", "description": "Top 10 in a stat: a season or all-time, totals or per game",
     "section": "League", "help": "`[stat] [season] [per_game] [playoffs] [team]` top 10",
     "options": [opt("stat", "Stat (default Points)", choices=STAT_CHOICES),
                 opt("season", "A season or All-time (default: latest season)", auto="leader_season"),
                 opt("per_game", "Per-game averages instead of totals", BOOLEAN),
                 opt("playoffs", "Playoffs instead of the regular season", BOOLEAN),
                 team_opt(description="Only this team")],
     "run": lambda c: d.leaders_response(c.s("stat"), c.s("season"), c.team(),
                                         "playoffs" if c.flag("playoffs") else "reg",
                                         "pg" if c.flag("per_game") else "total")},
    {"name": "odds", "description": "Playoff and title odds, league-wide or for one team",
     "section": "League", "help": "`[team]` playoff and title odds",
     "options": [team_opt(description="One team's detail (default: the league)")],
     "run": lambda c: L.odds_response(c.team())},
    {"name": "race", "description": "The award race ladder",
     "section": "League", "help": "`[award]` MVP, DPOY, ROTY, 6MOY or MIP race",
     "options": [opt("award", "Award (default MVP)", choices=AWARD_CHOICES)],
     "run": lambda c: L.race_response(c.s("award"))},
    {"name": "power-rankings", "description": "The latest published power rankings",
     "section": "League", "help": "latest consensus power rankings",
     "run": lambda c: L.rankings_response()},
    {"name": "injuries", "description": "The current injury report",
     "section": "League", "help": "`[team]` injury report",
     "options": [team_opt(description="Only this team")],
     "run": lambda c: L.injuries_response(c.team())},
    {"name": "moves", "description": "Recent transactions, league-wide or for one team",
     "section": "League", "help": "`[team]` recent transactions",
     "options": [team_opt(description="Only this team")],
     "run": lambda c: L.moves_response(c.team())},
    {"name": "champions", "description": "Every season's champion and runner-up",
     "section": "League", "help": "every champion and runner-up",
     "run": lambda c: d.champions_response()},
    {"name": "nbntv-schedule", "description": "Upcoming games flagged to be streamed",
     "section": "League", "help": "upcoming streamed games",
     "run": lambda c: d.nbntv_schedule_response()},

    # Members
    {"name": "profile", "description": "A member's GM record: team, seasons, playoffs, rings",
     "section": "Members", "help": "`[user]` GM record (also: right-click a user → Apps)",
     "options": [opt("user", "Member (default: you)", USER)],
     "run": lambda c: L.profile_response(_member_of_target(c))},
    {"name": "NBN profile", "type": USER_COMMAND, "section": None,
     "run": lambda c: L.profile_response(_member_of_target(c))},
    {"name": "mh2h", "description": "All-time head-to-head between two members",
     "section": "Members", "help": "`@member1 @member2` all-time head-to-head",
     "options": [opt("member1", "First member", USER, required=True),
                 opt("member2", "Second member", USER, required=True)],
     "run": lambda c: d.mh2h_response(c.s("member1"), c.s("member2"))},

    # Cards
    {"name": "card", "description": "Show off a trading card from your binder, front and back",
     "section": "Cards", "help": "`card` show off a card from your binder",
     "options": [opt("card", "One of your cards: start typing a player", required=True, auto="my_card")],
     "run": lambda c: _card_response(c)},

    # NB¥
    {"name": "nbyen", "description": "Your NB¥ balance (only you see it)",
     "section": "NB¥", "help": "your balance (private)",
     "run": lambda c: d.balance_response(c.invoker)},
    {"name": "nbyen-leaders", "description": "Net worth leaders: cash plus everything held",
     "section": "NB¥", "help": "net worth leaders",
     "run": lambda c: d.balances_response()},
    {"name": "trades", "description": "Wall Street profit and loss per stock",
     "section": "NB¥", "help": "`[member]` Wall Street P&L",
     "options": [opt("member", "Member name (default: you)", auto="member")],
     "run": lambda c: d.trades_response(c.invoker, c.s("member"))},
    {"name": "tip", "description": "Tip NB¥ to another member",
     "section": "NB¥", "help": "`user amount [message]` tip NB¥",
     "options": [opt("user", "Who to tip", USER, required=True),
                 opt("amount", "How much NB¥", INTEGER, required=True, min_value=1),
                 opt("message", "Optional note (shown for tips of 25 or more)")],
     "run": lambda c: d.tip_response(c.invoker, c.s("user"), c.s("amount"), c.s("message"))},

    # Account
    {"name": "whoami", "description": "Your Discord ID and linked NBN member",
     "section": "Account", "help": "your link status",
     "run": lambda c: d.whoami_response(c.invoker)},
    {"name": "token", "description": "Your NBN API token (only you see it)",
     "section": "Account", "help": "your API token (private)",
     "run": lambda c: d.token_response(c.invoker)},
    {"name": "link", "description": "(Admin) Link a Discord user to an NBN member",
     "section": "Account", "help": "`member user` (admin) link a Discord user",
     "options": [opt("member", "NBN member name", required=True, auto="member"),
                 opt("user", "Discord user to link", USER, required=True)],
     "run": lambda c: d.link_response(c.invoker, c.s("member"), c.s("user"))},
]

_PRIVATE_KEYS = {"run", "help", "section", "auto", "mine", "subs"}


def _clean_opt(o: dict) -> dict:
    out = {k: v for k, v in o.items() if k not in _PRIVATE_KEYS}
    if o.get("auto"):
        out["autocomplete"] = True
    return out


def _card_response(c: Ctx) -> dict:
    from .card_discord import card_response
    return card_response(c.invoker, c.s("card"))


def discord_definitions() -> list[dict]:
    """The bodies register_discord_commands.py PUTs to Discord."""
    defs = []
    for c in COMMANDS:
        if c.get("type") == USER_COMMAND:
            defs.append({"name": c["name"], "type": USER_COMMAND})
            continue
        body = {"name": c["name"], "description": c["description"]}
        if c.get("subs"):
            body["options"] = [{"name": s["name"], "description": s["description"], "type": SUB_COMMAND,
                                "options": [_clean_opt(o) for o in s.get("options", [])]}
                               for s in c["subs"]]
        elif c.get("options"):
            body["options"] = [_clean_opt(o) for o in c["options"]]
        defs.append(body)
    return defs


def _find(data: dict) -> tuple[Optional[dict], list[dict]]:
    """(the row that answers this invocation, the options given to it)."""
    name = data.get("name", "")
    row = next((c for c in COMMANDS if c["name"] == name), None)
    opts = data.get("options") or []
    if row and row.get("subs"):
        sub_given = next((o for o in opts if o.get("type") == SUB_COMMAND), None)
        if not sub_given:
            return None, []
        row = next((s for s in row["subs"] if s["name"] == sub_given["name"]), None)
        opts = sub_given.get("options") or []
    return row, opts


# ── Answering ────────────────────────────────────────────────────────────────

def dispatch(data: dict, invoker: dict, channel_id: str = "") -> dict:
    row, opts = _find(data)
    if not row:
        return d._error(f"Unknown command: {data.get('name', '')}")
    ctx = Ctx(opts, row.get("options", []), invoker, channel_id, str(data.get("target_id") or ""))
    try:
        return row["run"](ctx)
    except Bad as e:
        return d._error(str(e))


def help_response() -> dict:
    sections: dict[str, list[str]] = {}

    def line(prefix: str, r: dict) -> str:
        h = r["help"]
        if h.startswith("`"):
            args, _, rest = h[1:].partition("`")
            return f"`{prefix} {args}` — {rest.strip()}"
        return f"`{prefix}` — {h}"

    for c in COMMANDS:
        if not c.get("section"):
            continue
        if c.get("subs"):
            for s in c["subs"]:
                sections.setdefault(c["section"], []).append(line(f"/{c['name']} {s['name']}", s))
        else:
            sections.setdefault(c["section"], []).append(line(f"/{c['name']}", c))
    fields = [{"name": t, "value": "\n".join(v)[:1024], "inline": False}
              for t, v in sections.items() if t != "Help"]
    embed = {
        "title": "NBN Bot — Commands",
        "color": d.NBN_BLUE,
        "description": "Names autocomplete as you type. Team commands default to your own "
                       "team (or the front office thread you're in).",
        "fields": fields,
        "footer": {"text": "nbn.today"},
    }
    return {"type": d.CHANNEL_MESSAGE, "data": {"embeds": [embed], "flags": d.EPHEMERAL}}


# ── Autocomplete ─────────────────────────────────────────────────────────────

def _focused(opts: list[dict]) -> Optional[dict]:
    return next((o for o in opts if o.get("focused")), None)


def _rank(q: str, label: str) -> Optional[int]:
    lab = d._norm(label)
    if not q:
        return 2
    if lab.startswith(q):
        return 0
    if any(w.startswith(q) for w in lab.split()):
        return 1
    if q in lab:
        return 2
    return None


def _players(q: str) -> list[dict]:
    from .players import player_bios_shared, ovr_shared, _display_name
    bios, ovr, teams = player_bios_shared(), ovr_shared(), L.slug_teams()
    hits = []
    for slug, b in bios.items():
        name = _display_name(b.get("name") or slug)
        r = _rank(q, name)
        if r is None:
            continue
        o = (ovr.get(slug) or [{}])[-1].get("ovr") or 0
        hits.append((r, slug not in teams, -o, name, slug))
    hits.sort()
    out = []
    for _, _, o, name, slug in hits[:AUTOCOMPLETE_LIMIT]:
        team = teams.get(slug, "")
        label = name + (f" · {team}" if team else "") + (f" · {-o}" if o else "")
        out.append({"name": label[:100], "value": slug})
    return out


def _teams(q: str) -> list[dict]:
    hits = []
    for t, n in TEAM_NAMES.items():
        r = 0 if t.lower().startswith(q) else _rank(q, n)
        if r is not None:
            hits.append((r, t, n))
    return [{"name": f"{t} — {n}", "value": t} for _, t, n in sorted(hits)[:AUTOCOMPLETE_LIMIT]]


def _seasons() -> list[str]:
    rows = d._load_csv(d.STANDINGS_CSV)
    return sorted({r["SEASON"] for r in rows if r.get("SEASON")}, key=d._season_sort_key, reverse=True)


def _season_choices(q: str, all_time: bool) -> list[dict]:
    out = [{"name": "All-time", "value": "all"}] if all_time else []
    out += [{"name": s, "value": s} for s in _seasons()]
    return [c for c in out if not q or q in d._norm(c["name"])][:AUTOCOMPLETE_LIMIT]


def _members(q: str) -> list[dict]:
    from .auth import load_members
    names = sorted(load_members(), key=str.lower)
    hits = sorted((r, n.lower(), n) for n in names if (r := _rank(q, n)) is not None)
    return [{"name": n[:100], "value": n} for _, _, n in hits[:AUTOCOMPLETE_LIMIT]]


def _result_dates(q: str) -> list[dict]:
    from .game_highs import get_index
    from .storage import _current_league_year
    index = get_index()[0]
    sid = index.strings.ids.get(_current_league_year())
    vals, dates, seasons = index.strings.values, index.meta["date"], index.meta["season"]
    days = sorted({vals[dates[i]] for i in range(index.n) if seasons[i] == sid}, reverse=True)
    return [{"name": x, "value": x} for x in days if not q or q in d._norm(x)][:AUTOCOMPLETE_LIMIT]


SOURCES: dict[str, Callable[[str], list[dict]]] = {
    "player": _players,
    "team": _teams,
    "season": lambda q: _season_choices(q, False),
    "leader_season": lambda q: _season_choices(q, True),
    "member": _members,
    "result_date": _result_dates,
}


def _my_cards(q: str, invoker: dict) -> list[dict]:
    from .card_discord import choices
    return choices(q, invoker)


# Sources that answer from who is typing, not only what.
INVOKER_SOURCES: dict[str, Callable[[str, dict], list[dict]]] = {
    "my_card": _my_cards,
}


def autocomplete(data: dict, invoker: Optional[dict] = None) -> list[dict]:
    row, opts = _find(data)
    focus = _focused(opts)
    if not row or not focus:
        return []
    spec = next((o for o in row.get("options", []) if o["name"] == focus["name"]), {})
    q = d._norm(str(focus.get("value") or ""))
    if spec.get("auto", "") in INVOKER_SOURCES:
        return INVOKER_SOURCES[spec["auto"]](q, invoker or {})
    src = SOURCES.get(spec.get("auto", ""))
    if not src:
        return []
    return src(q)
