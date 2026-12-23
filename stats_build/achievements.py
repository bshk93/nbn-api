"""Player achievements: badges earned from the box scores.

    python3 -m stats_build.achievements              # write into NBN_OUT_DIR
    python3 -m stats_build.achievements --dry-run    # print counts, write nothing

Two outputs under `derived/players/`:

- `player-achievement-defs.csv`: the catalog, one row per achievement (KEY,
  NAME, GROUP, DESCRIPTION, in display order). The page reads names and
  descriptions from here, so `DEFS` below is the only place an achievement is
  defined.
- `player-achievements.csv`: one row per time a player earned one (SLUG,
  PLAYER, KEY, SEASON, TYPE, TEAM, DATE, DETAIL). A player can earn the same
  achievement more than once: every 40-point playoff game is a row.

Not to be confused with *member* achievements (`routers/achievements.py`, the
NB¥ awards for league members). These are for players.

**Why it is cheap.** The old R version (nothing-but-stats) looped over every
player and re-grouped the whole box score table inside each loop, so the work
was players x rules x table. This does one pass per season file over every
player at once, then one group-by per season for leaders and team shares:
about 4 seconds and a few tens of MB for every game since 20-21. So it is a
full recompute on every build, like the rest of `stats_build`, and a corrected
box score fixes its achievements on the next build with nothing to drift.

Files are read one at a time and kept as compact tuples, not the whole
history as dicts (that would be ~250 MB).

Rules worth knowing before changing one:

- **Regular season and playoffs never mix.** Game achievements in `DEFS`
  marked REG count regular-season games only; the playoff ones count playoff
  games only. A regular-season streak carries across seasons (the NBA way, and
  how `routers/player_insights.py` counts its streaks) but never into or out
  of the playoffs. A playoff streak stays inside one postseason.
- **Thresholds that only go up are awarded as soon as they are crossed**
  (2,000 points, 3,000 minutes, four teams in a season, a career milestone,
  a streak). Anything
  that can still change before the season ends (leading the league, a share of
  the team's points, shooting splits, a win rate) waits for the season to be
  over: a regular season is over once its playoff file exists, a postseason
  once the Finals has a winner.
- **A streak is earned once per run**, dated the game it reached the bar; DETAIL
  carries how long the run finally went.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from pathlib import Path

from stats_build import csvio, pipeline
from stats_build.buildargs import DATA_DIR, OUT_DIR, BuildArgs

DEFS_OUTPUT = "players/player-achievement-defs.csv"
OUTPUT = "players/player-achievements.csv"

DEFS_HEADER = ["KEY", "NAME", "GROUP", "DESCRIPTION"]
HEADER = ["SLUG", "PLAYER", "KEY", "SEASON", "TYPE", "TEAM", "DATE", "DETAIL"]

# Display order is this order.
DEFS: list[tuple[str, str, str, str]] = [
    # key, name, group, description
    ("lead_pts", "I'm Him", "Season leader", "Lead the league in points."),
    ("lead_ast", "Jake from State Farm", "Season leader", "Lead the league in assists."),
    ("lead_reb", "Director of Boards", "Season leader", "Lead the league in rebounds."),
    ("lead_stl", "Mr. Steal Yo Girl", "Season leader", "Lead the league in steals."),
    ("lead_blk", "Turn Down the Sliders", "Season leader", "Lead the league in blocks."),
    ("lead_3pm", "Splash Brother", "Season leader", "Lead the league in three-pointers made."),
    ("lead_pf", "Enforcer", "Season leader", "Lead the league in fouls."),

    ("carry_job", "Carry Job", "Season", "Score 25% of your team's points in a season (41+ games)."),
    ("waiter", "The Waiter", "Season", "Log 30% of your team's assists in a season (41+ games)."),
    ("do_it_all", "Do-It-All", "Season", "Lead your team in points, rebounds and assists in the same season."),
    ("pts_2000", "2K Club", "Season", "Score 2,000 points in a season."),
    ("ast_700", "Sharing Is Caring", "Season", "Record 700 assists in a season."),
    ("reb_1000", "GETDAFUCKOUTTAHEREIGOTIT", "Season", "Record 1,000 rebounds in a season."),
    ("stl_150", "Grand Theft Auto", "Season", "Record 150 steals in a season."),
    ("blk_200", "Send It Back", "Season", "Record 200 blocks in a season."),
    ("ft_merchant", "Free Throw Merchant", "Season",
     "Score 500 points in a season with at least 25% of them from the line."),
    ("fifty_forty_ninety", "50/40/90 Club", "Season",
     "Shoot .500 from the field, .400 from three and .900 from the line "
     "(at least 300 field goals, 82 threes and 125 free throws made)."),
    ("singler_line", "The Singler Line", "Season",
     "Finish a season with shooting splits that add up to less than 1.000 "
     "(at least 300 field goals, 82 threes and 125 free throws attempted)."),
    ("tank_commander", "Tank Commander", "Season",
     "Play 25 minutes a game over at least 50 games and win 25% or fewer of them."),
    ("iron_man", "Iron Man", "Season", "Play 3,000 minutes in a season."),
    ("hot_potato", "Hot Potato", "Season", "Play for four different teams in one season."),

    ("one_man_show", "One Man Show", "Game", "Record a Game Score of 50 or higher."),
    ("stinker", "Stinker", "Game", "Record a Game Score of -10 or lower."),
    ("snell", "The Snell Award", "Game",
     "Play at least 28 minutes with no points, rebounds, assists, steals or blocks."),
    ("specialist", "Specialist", "Game", "Score 21 or more points, all of them from three."),
    ("five_by_five", "Well-Rounded", "Game", "Record a 5x5: five or more points, rebounds, assists, steals and blocks."),
    ("pts_70", "Empty Calories", "Game", "Score 70 points in a game."),
    ("pts_81", "Mamba Mentality", "Game", "Score 81 points in a game."),
    ("pts_100", "Son of Wilt", "Game", "Score 100 points in a game."),

    ("streak_20", "Bucket Getter", "Streak", "Score 20 or more in 20 straight regular-season games."),
    ("streak_dd", "Double-Double Machine", "Streak", "Record a double-double in 15 straight regular-season games."),

    ("career_pts", "10,000 Points", "Career", "Score 10,000 career regular-season points."),
    ("career_reb", "5,000 Rebounds", "Career", "Grab 5,000 career regular-season rebounds."),
    ("career_ast", "3,000 Assists", "Career", "Dish 3,000 career regular-season assists."),
    ("career_stl", "1,000 Steals", "Career", "Record 1,000 career regular-season steals."),
    ("career_blk", "1,000 Blocks", "Career", "Record 1,000 career regular-season blocks."),
    ("career_3pm", "1,000 Threes", "Career", "Make 1,000 career regular-season threes."),

    ("po_50", "Playoff 50", "Playoffs", "Score 50 or more in a playoff game."),
    ("po_triple_double", "Playoff Triple-Double", "Playoffs", "Record a triple-double in a playoff game."),
    ("closer", "Closer", "Playoffs", "Post the best Game Score for the winners in a series-clinching game."),
    ("po_riser", "Playoff Riser", "Playoffs",
     "Score 25% more per game in the playoffs than in that regular season "
     "(8+ playoff games, 10+ points a game in the regular season)."),
    ("po_streak_25", "Playoff Takeover", "Playoffs", "Score 25 or more in 5 straight playoff games in one postseason."),
    ("po_snell", "The Snell Award: Playoff Edition", "Playoffs",
     "Play at least 28 minutes of a playoff game with no points, rebounds, assists, steals or blocks."),
]
KEYS = [d[0] for d in DEFS]
ORDER = {k: i for i, k in enumerate(KEYS)}

LEADERS = {"lead_pts": "P", "lead_ast": "A", "lead_reb": "R", "lead_stl": "S",
           "lead_blk": "B", "lead_3pm": "3PM", "lead_pf": "PF"}
LEADER_WORDS = {"P": "points", "A": "assists", "R": "rebounds", "S": "steals",
                "B": "blocks", "3PM": "threes", "PF": "fouls"}
SEASON_TOTALS = {"pts_2000": ("P", 2000, "points"), "ast_700": ("A", 700, "assists"),
                 "iron_man": ("M", 3000, "minutes"),
                 "reb_1000": ("R", 1000, "rebounds"), "stl_150": ("S", 150, "steals"),
                 "blk_200": ("B", 200, "blocks")}
CAREER = {"career_pts": ("P", 10000, "points"), "career_reb": ("R", 5000, "rebounds"),
          "career_ast": ("A", 3000, "assists"), "career_stl": ("S", 1000, "steals"),
          "career_blk": ("B", 1000, "blocks"), "career_3pm": ("3PM", 1000, "threes")}
STREAKS = {"streak_20": (lambda g: g.s["P"] >= 20, 20, "20-point games"),
           "streak_dd": (lambda g: _tens(g) >= 2, 15, "double-doubles")}
PO_STREAKS = {"po_streak_25": (lambda g: g.s["P"] >= 25, 5, "25-point playoff games")}

STATS = ("M", "P", "R", "A", "S", "B", "3PM", "3PA", "FGM", "FGA", "FTM", "FTA", "PF")
SHARE_MIN_GAMES = 41


class Game:
    """One player's line in one game, kept small."""
    __slots__ = ("date", "slug", "name", "team", "opp", "win", "rnd", "s", "gmsc")

    def __init__(self, r: dict):
        raw = pipeline.PLAYER_FIXES.get(r["PLAYER"], r["PLAYER"])
        self.name = pipeline.title_case(raw)
        self.slug = pipeline.player_slug(self.name)
        self.date = r["DATE"]
        self.team = r.get("TEAM") or ""
        self.opp = (r.get("OPP_TEAM") or r.get("OPP") or "").replace("@", "").strip()
        self.win = r.get("WL") == "W"
        self.rnd = (r.get("ROUND") or "").strip()
        self.s = {k: pipeline._stat(r, k) or 0.0 for k in STATS}
        self.gmsc = pipeline.game_score(r)


def _tens(g: Game) -> int:
    return sum(g.s[k] >= 10 for k in ("P", "R", "A", "S", "B"))


def _num(v: float) -> str:
    return f"{int(v):,}" if v == int(v) else f"{v:,.1f}"


def _read(path: Path) -> list[Game]:
    with path.open(newline="", encoding="utf-8") as fh:
        games = [Game(r) for r in pipeline.dict_rows(fh)
                 if r.get("PLAYER") and r.get("DATE") and pipeline.counts(r) and pipeline.played(r)]
    games.sort(key=lambda g: (g.date, g.slug))
    return games


def season_files(data_dir: Path) -> tuple[list[tuple[str, Path]], dict[str, Path]]:
    """([(season, regular-season file)] in order, {season: playoff file})."""
    reg, po = [], {}
    for playoffs in (False, True):
        pattern = "allstats-playoffs-*.csv" if playoffs else "allstats-[0-9]*.csv"
        for path in sorted(Path(data_dir).glob(pattern)):
            label = pipeline._season_label(path.name, playoffs)
            if label is None:
                continue
            season = label.replace(" Playoffs", "")
            if playoffs:
                po[season] = path
            else:
                reg.append((season, path))
    return reg, po


class Awards:
    def __init__(self):
        self.rows: list[list] = []

    def add(self, g_or_slug, key: str, season: str, kind: str, team: str = "",
            date: str = "", detail: str = "", name: str = ""):
        if isinstance(g_or_slug, Game):
            slug, name = g_or_slug.slug, g_or_slug.name
        else:
            slug = g_or_slug
        self.rows.append([slug, name, key, season, kind, team, date, detail])


def _game_awards(out: Awards, g: Game, season: str):
    s = g.s
    opp = f" vs {g.opp}" if g.opp else ""
    if g.gmsc is not None and g.gmsc >= 50:
        out.add(g, "one_man_show", season, "REG", g.team, g.date, f"{g.gmsc:g} Game Score{opp}")
    if g.gmsc is not None and g.gmsc <= -10:
        out.add(g, "stinker", season, "REG", g.team, g.date, f"{g.gmsc:g} Game Score{opp}")
    if s["M"] >= 28 and not any(s[k] for k in ("P", "R", "A", "S", "B")):
        out.add(g, "snell", season, "REG", g.team, g.date, f"{_num(s['M'])} minutes{opp}")
    if s["P"] >= 21 and s["P"] == 3 * s["3PM"]:
        out.add(g, "specialist", season, "REG", g.team, g.date, f"{_num(s['P'])} points, all threes{opp}")
    if all(s[k] >= 5 for k in ("P", "R", "A", "S", "B")):
        out.add(g, "five_by_five", season, "REG", g.team, g.date,
                f"{_num(s['P'])}/{_num(s['R'])}/{_num(s['A'])}/{_num(s['S'])}/{_num(s['B'])}{opp}")
    for key, bar in (("pts_70", 70), ("pts_81", 81), ("pts_100", 100)):
        if s["P"] >= bar:
            out.add(g, key, season, "REG", g.team, g.date, f"{_num(s['P'])} points{opp}")


def _playoff_game_awards(out: Awards, g: Game, season: str):
    s = g.s
    opp = f" vs {g.opp}" if g.opp else ""
    if s["P"] >= 50:
        out.add(g, "po_50", season, "PLAYOFF", g.team, g.date, f"{_num(s['P'])} points{opp}")
    if _tens(g) >= 3:
        out.add(g, "po_triple_double", season, "PLAYOFF", g.team, g.date,
                f"{_num(s['P'])} pts, {_num(s['R'])} reb, {_num(s['A'])} ast{opp}")
    if s["M"] >= 28 and not any(s[k] for k in ("P", "R", "A", "S", "B")):
        out.add(g, "po_snell", season, "PLAYOFF", g.team, g.date, f"{_num(s['M'])} minutes{opp}")


class Streaks:
    """Running streaks for a set of tests, earned once per run."""

    def __init__(self, tests: dict, kind: str):
        self.tests, self.kind = tests, kind
        self.run: dict[tuple[str, str], int] = defaultdict(int)
        self.open: dict[tuple[str, str], list] = {}   # the award row of a run still going

    def step(self, out: Awards, g: Game, season: str):
        for key, (test, bar, what) in self.tests.items():
            k = (g.slug, key)
            if test(g):
                self.run[k] += 1
                if self.run[k] == bar:
                    out.add(g, key, season, self.kind, g.team, g.date)
                    self.open[k] = out.rows[-1]
                if self.run[k] >= bar:
                    self.open[k][7] = f"{self.run[k]} straight {what}"
            else:
                self.run[k] = 0
                self.open.pop(k, None)


def _season_awards(out: Awards, games: list[Game], season: str, done: bool, career: dict,
                   career_hit: set, streaks: Streaks) -> dict[str, tuple[float, int]]:
    """Every regular-season award for one season. Returns {slug: (points, games)}."""
    tot: dict[str, dict] = defaultdict(lambda: defaultdict(float))       # slug, all teams
    stint: dict[tuple[str, str], dict] = defaultdict(lambda: defaultdict(float))   # slug, team
    team_game: dict[tuple[str, str], dict] = defaultdict(lambda: defaultdict(float))  # team, date
    names: dict[str, str] = {}
    teams_of: dict[str, list[str]] = defaultdict(list)
    crossed: set = set()

    for g in games:
        names[g.slug] = g.name
        _game_awards(out, g, season)
        streaks.step(out, g, season)
        t, st, tg = tot[g.slug], stint[(g.slug, g.team)], team_game[(g.team, g.date)]
        for k in STATS:
            t[k] += g.s[k]
            st[k] += g.s[k]
            tg[k] += g.s[k]
        t["G"] += 1
        t["W"] += g.win
        st["G"] += 1
        if g.team and g.team not in teams_of[g.slug]:
            teams_of[g.slug].append(g.team)
            if len(teams_of[g.slug]) == 4:
                out.add(g, "hot_potato", season, "REG", "", g.date, ", ".join(teams_of[g.slug]))
        for key, (col, bar, what) in SEASON_TOTALS.items():
            if (g.slug, key) not in crossed and t[col] >= bar:
                crossed.add((g.slug, key))
                out.add(g, key, season, "REG", g.team, g.date, f"reached {bar:,} {what}")
        c = career[g.slug]
        for col in ("P", "R", "A", "S", "B", "3PM"):
            c[col] += g.s[col]
        for key, (col, bar, what) in CAREER.items():
            if (g.slug, key) not in career_hit and c[col] >= bar:
                career_hit.add((g.slug, key))
                out.add(g, key, season, "REG", g.team, g.date, f"reached {bar:,} {what}")

    if done:
        for key, col in LEADERS.items():
            best = max((t[col] for t in tot.values()), default=0)
            if best > 0:
                for slug, t in tot.items():
                    if t[col] == best:
                        out.add(slug, key, season, "REG", "/".join(teams_of[slug]), "",
                                f"{_num(best)} {LEADER_WORDS[col]}", names[slug])

        # Team share: the player's total over the team's total in the games he played.
        team_in_his_games: dict[tuple[str, str], dict] = defaultdict(lambda: defaultdict(float))
        for g in games:
            tg = team_game[(g.team, g.date)]
            acc = team_in_his_games[(g.slug, g.team)]
            acc["P"] += tg["P"]
            acc["A"] += tg["A"]
        team_best: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for (slug, team), st in stint.items():
            for col in ("P", "R", "A"):
                team_best[team][col] = max(team_best[team][col], st[col])
        for (slug, team), st in stint.items():
            if st["G"] >= SHARE_MIN_GAMES:
                acc = team_in_his_games[(slug, team)]
                if acc["P"] and st["P"] / acc["P"] >= 0.25:
                    out.add(slug, "carry_job", season, "REG", team, "",
                            f"{st['P'] / acc['P']:.1%} of {team}'s points", names[slug])
                if acc["A"] and st["A"] / acc["A"] >= 0.30:
                    out.add(slug, "waiter", season, "REG", team, "",
                            f"{st['A'] / acc['A']:.1%} of {team}'s assists", names[slug])
            if st["P"] > 0 and all(st[c] == team_best[team][c] for c in ("P", "R", "A")):
                out.add(slug, "do_it_all", season, "REG", team, "",
                        f"{_num(st['P'])} pts, {_num(st['R'])} reb, {_num(st['A'])} ast", names[slug])

        for slug, t in tot.items():
            team = "/".join(teams_of[slug])
            G = t["G"]
            if t["P"] >= 500 and t["FTM"] >= 0.25 * t["P"]:
                out.add(slug, "ft_merchant", season, "REG", team, "",
                        f"{_num(t['FTM'])} of {_num(t['P'])} points from the line", names[slug])
            fg = t["FGM"] / t["FGA"] if t["FGA"] else 0
            tp = t["3PM"] / t["3PA"] if t["3PA"] else 0
            ft = t["FTM"] / t["FTA"] if t["FTA"] else 0
            splits = f"{fg:.3f}/{tp:.3f}/{ft:.3f}".replace("0.", ".")
            if (t["FGM"] >= 300 and t["3PM"] >= 82 and t["FTM"] >= 125
                    and fg >= 0.5 and tp >= 0.4 and ft >= 0.9):
                out.add(slug, "fifty_forty_ninety", season, "REG", team, "", splits, names[slug])
            if t["FGA"] >= 300 and t["3PA"] >= 82 and t["FTA"] >= 125 and fg + tp + ft < 1:
                out.add(slug, "singler_line", season, "REG", team, "", splits, names[slug])
            if G >= 50 and t["M"] / G >= 25 and t["W"] <= 0.25 * G:
                out.add(slug, "tank_commander", season, "REG", team, "",
                        f"{int(t['W'])}-{int(G - t['W'])} in his games", names[slug])

    return {slug: (t["P"], int(t["G"])) for slug, t in tot.items()}


def _playoff_awards(out: Awards, games: list[Game], season: str, reg_ppg: dict):
    streaks = Streaks(PO_STREAKS, "PLAYOFF")    # fresh each postseason
    for g in games:
        _playoff_game_awards(out, g, season)
        streaks.step(out, g, season)

    # Series clinchers: the game in which a team reaches its fourth win.
    by_game: dict[tuple[str, str], list[Game]] = defaultdict(list)
    for g in games:
        by_game[(g.date, g.team)].append(g)
    wins: Counter = Counter()
    finals_won = False
    for (date, team) in sorted(by_game):
        lines = by_game[(date, team)]
        if not lines[0].win or not lines[0].rnd:
            continue
        wins[(lines[0].rnd, team)] += 1
        if wins[(lines[0].rnd, team)] == 4:
            if lines[0].rnd == "4":
                finals_won = True
            scored = [g for g in lines if g.gmsc is not None]
            if scored:
                best = max(g.gmsc for g in scored)
                for g in scored:
                    if g.gmsc == best:
                        out.add(g, "closer", season, "PLAYOFF", team, date,
                                f"{g.gmsc:g} Game Score to close out {g.opp} (round {g.rnd})")

    if finals_won:
        tot: dict[str, list] = defaultdict(lambda: [0.0, 0, "", ""])
        for g in games:
            t = tot[g.slug]
            t[0] += g.s["P"]
            t[1] += 1
            t[2], t[3] = g.name, g.team
        for slug, (pts, G, name, team) in tot.items():
            rp, rg = reg_ppg.get(slug, (0.0, 0))
            if G >= 8 and rg and rp / rg >= 10 and pts / G >= 1.25 * (rp / rg):
                out.add(slug, "po_riser", season, "PLAYOFF", team, "",
                        f"{pts / G:.1f} a game in the playoffs, {rp / rg:.1f} in the season", name)


def achievements(data_dir: Path) -> list[list]:
    reg_files, po_files = season_files(data_dir)
    out = Awards()
    career: dict[str, dict] = defaultdict(lambda: defaultdict(float))
    career_hit: set = set()
    streaks = Streaks(STREAKS, "REG")    # carries across regular seasons
    for season, path in reg_files:
        reg_ppg = _season_awards(out, _read(path), season, season in po_files,
                                 career, career_hit, streaks)
        if season in po_files:
            _playoff_awards(out, _read(po_files[season]), season, reg_ppg)
    kind = {"REG": 0, "PLAYOFF": 1}
    out.rows.sort(key=lambda r: (r[0], r[3], kind[r[4]], ORDER[r[2]], r[6], r[5]))
    return out.rows


def defs_rows() -> list[list]:
    return [list(d) for d in DEFS]


def write(out_dir: Path, data_dir: Path) -> list[str]:
    csvio.write_csv(Path(out_dir) / DEFS_OUTPUT, DEFS_HEADER, defs_rows())
    csvio.write_csv(Path(out_dir) / OUTPUT, HEADER, achievements(Path(data_dir)))
    return [DEFS_OUTPUT, OUTPUT]


def summary(rows: list[list]) -> str:
    name = {d[0]: d[1] for d in DEFS}
    times = Counter(r[2] for r in rows)
    players = defaultdict(set)
    for r in rows:
        players[r[2]].add(r[0])
    lines = [f"  {name[k]:<34} {times[k]:>5} times  {len(players[k]):>4} players" for k in KEYS]
    per = Counter(r[0] for r in rows)
    lines.append(f"  {len(rows)} awards to {len(per)} players")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="stats_build.achievements", description=__doc__.split("\n")[0])
    ap.add_argument("--season", help="unused; every season is built. Accepted for symmetry")
    ap.add_argument("--data-dir", type=Path, default=DATA_DIR)
    ap.add_argument("--out", type=Path, default=OUT_DIR)
    ap.add_argument("--dry-run", action="store_true", help="print the counts, write nothing")
    a = ap.parse_args(argv)
    BuildArgs.resolve(a.season, None)
    if a.dry_run:
        print(summary(achievements(a.data_dir)))
        return 0
    written = write(a.out, a.data_dir)
    print(f"achievements: wrote {', '.join(written)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
