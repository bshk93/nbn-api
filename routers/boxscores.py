import csv
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from array import array
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

import allstats_files
import season_clock
from stats_build import checks as stats_checks
from stats_build.pipeline import played

from .constants import (
    DATA_DIR, PLAYER_BIOS_FILE, PENDING_BOXSCORES_DIR, MANUAL_QUEUE_FILE,
    BUILD_STATUS_FILE, BUILD_SCRIPT, DERIVED_DIR, VALID_TEAMS, _manual_queue_lock,
    _build_trigger_lock, logger,
)
from .storage import read_csv, log_write, _current_league_year, _atomic_write, _save_json
from .allstats_guard import write_allstats, AllstatsGuardError
from .boxscore_provenance import record_commit
from . import fo_hooks, game_starters, odds_refresh
from . import boxscore_shots as shots
from . import game_day_notify
from . import results_post
from .auth import require_any_role, require_role
from .players import load_player_bios, player_bios_shared
from .bets import _award_submission_reward, _award_amount, NBY_BOXSCORE_REWARD

router = APIRouter()

REG_ALLSTATS_HEADERS = [
    "TEAM","DATE","OPP","OPP_RAW","PLAYER","M","P","R","OR","DR","A","S","B","TO",
    "FGM","FGA","FGPCT","3PM","3PA","3PPCT","FTM","FTA","FTPCT","PF","OPP_TEAM",
    "TD","BOX"," ","TEAM_PTS","OPP_TEAM_PTS","AGE","WL","gametype",
]
PLAYOFF_ALLSTATS_HEADERS = [
    "TEAM","DATE","OPP","OPP_RAW","PLAYER","M","P","R","OR","DR","A","S","B","TO",
    "FGM","FGA","FGPCT","3PM","3PA","3PPCT","FTM","FTA","FTPCT","PF","OPP_TEAM",
    "TD","BOX"," ","TEAM_PTS","OPP_TEAM_PTS","AGE","WL","GAME","ROUND","gametype",
]


def _settle_pickem(season: str) -> None:
    """Pay any Pick'em prize a commit made due. Its own function so tests that
    commit a box score can stub it: it posts to the real NB¥ ledger."""
    from .pickem import settle_quietly
    settle_quietly(season)


def allstats_path(season: str, game_type: str):
    if game_type.upper() == "PLAYOFF":
        year = season.split("-")[-1]
        return DATA_DIR / f"allstats-playoffs-{year}.csv"
    return DATA_DIR / f"allstats-{season}.csv"


def _safe_pct(made: int, att: int) -> str:
    return str(made / att) if att > 0 else "NA"


def _triple_double(pts, reb, ast, stl, blk) -> str:
    return "1" if sum(1 for v in [pts, reb, ast, stl, blk] if v >= 10) >= 3 else "0"


def _calc_age(dob_str: str, game_date_str: str) -> str:
    try:
        dob = datetime.strptime(dob_str, "%Y-%m-%d")
        gd = datetime.strptime(game_date_str, "%Y-%m-%d")
        return f"{(gd - dob).days / 365.25:.5f}"
    except Exception:
        return "NA"


def _build_allstats_row(
    team: str, opp: str, date: str, player_name: str, slug: str,
    min_: int, pts: int, reb: int, oreb: int, dreb: int,
    ast: int, stl: int, blk: int, tov: int, pf: int,
    fgm: int, fga: int, tpm: int, tpa: int, ftm: int, fta: int,
    team_pts: int, opp_pts: int, wl: str, game_type: str,
    game_num: Optional[int], round_num: Optional[int],
    bios: dict,
) -> dict:
    age = _calc_age(bios.get(slug, {}).get("dob", ""), date)
    row = {
        "TEAM": team.upper(),
        "DATE": date,
        "OPP": opp.upper(),
        "OPP_RAW": opp.lstrip("@").upper(),
        "PLAYER": player_name,
        "M": str(min_),
        "P": str(pts),
        "R": str(reb),
        "OR": str(oreb),
        "DR": str(dreb),
        "A": str(ast),
        "S": str(stl),
        "B": str(blk),
        "TO": str(tov),
        "FGM": str(fgm),
        "FGA": str(fga),
        "FGPCT": _safe_pct(fgm, fga),
        "3PM": str(tpm),
        "3PA": str(tpa),
        "3PPCT": _safe_pct(tpm, tpa),
        "FTM": str(ftm),
        "FTA": str(fta),
        "FTPCT": _safe_pct(ftm, fta),
        "PF": str(pf),
        "OPP_TEAM": opp.lstrip("@").upper(),
        "TD": _triple_double(pts, reb, ast, stl, blk),
        "BOX": "0",
        " ": "",
        "TEAM_PTS": str(team_pts),
        "OPP_TEAM_PTS": str(opp_pts),
        "AGE": age,
        "WL": wl,
    }
    if game_type.upper() == "PLAYOFF":
        row["GAME"] = str(game_num) if game_num is not None else ""
        row["ROUND"] = str(round_num) if round_num is not None else ""
    row["gametype"] = "PLAYOFF" if game_type.upper() == "PLAYOFF" else "REG"
    return row


# ── Screenshot formats ────────────────────────────────────────────────────────

# PNG, JPEG, GIF and WebP are what /parse-boxscores can actually read. A pending
# screenshot in any other format is unparseable, and the failure would otherwise
# surface mid-parse with the game already queued — so the upload is refused.


def _sniff_image_ext(data: bytes) -> Optional[str]:
    """Extension for the image's real format, or None if it isn't one we can read.

    Sniffed from the leading bytes rather than the filename: a phone can hand us
    a .heic named .png, and an extension we derive ourselves also can't carry
    anything unexpected into the path we write.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def _heif_brand(data: bytes) -> Optional[str]:
    """The ISO-BMFF brand of a HEIC/AVIF file, so the error can name the format."""
    if data[4:8] != b"ftyp":
        return None
    brand = data[8:12].decode("ascii", "replace").strip()
    if brand in {"heic", "heix", "hevc", "hevx", "mif1", "msf1"}:
        return "HEIC"
    if brand in {"avif", "avis"}:
        return "AVIF"
    return None


def _checked_image_ext(data: bytes, label: str) -> str:
    """Sniffed extension, or a 415 naming what arrived and what is accepted."""
    ext = _sniff_image_ext(data)
    if ext:
        return ext
    got = _heif_brand(data) or "that format"
    raise HTTPException(
        status_code=415,
        detail=f"The {label} screenshot is {got}, which cannot be read. "
               f"Upload a PNG, JPEG, GIF or WebP — on iPhone, Settings › Camera › "
               f"Formats › Most Compatible, or share the image rather than the file.",
    )


# ── Build status/trigger ──────────────────────────────────────────────────────

# A build takes under a minute. One still "running" after this long is not.
BUILD_STALE_AFTER = timedelta(minutes=30)


def _load_build_status() -> dict:
    if BUILD_STATUS_FILE.exists():
        try:
            return json.loads(BUILD_STATUS_FILE.read_text())
        except Exception:
            logger.warning("unreadable %s; reporting no build status", BUILD_STATUS_FILE, exc_info=True)
    return {"status": "idle"}


def _save_build_status(status: dict) -> None:
    _atomic_write(BUILD_STATUS_FILE, json.dumps(status))


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True
    return True


def _build_is_live(status: dict) -> bool:
    """A "running" status that really is running.

    The status file outlives the process that wrote it. `deploy.sh` restarts
    the API, which kills a build mid-run, and the file then says "running"
    forever — and every later commit used to read that and skip its build.
    So "running" only counts while the build's process exists and is younger
    than BUILD_STALE_AFTER.
    """
    if status.get("status") != "running":
        return False
    pid = status.get("pid")
    if pid is not None and not _pid_alive(pid):
        return False
    try:
        started = datetime.fromisoformat(status["started_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return datetime.now(timezone.utc) - started < BUILD_STALE_AFTER


def _read_build_status() -> dict:
    status = _load_build_status()
    if status.get("status") == "running" and not _build_is_live(status):
        return {
            "status": "error",
            "started_at": status.get("started_at"),
            "error": "The build was interrupted (most likely the API restarted "
                     "mid-build). The next commit or a manual trigger rebuilds.",
        }
    return status


def _run_build_once(started: str) -> dict:
    """Run build.sh once and return the status it finished with."""
    try:
        proc = subprocess.Popen(
            ["bash", str(BUILD_SCRIPT), "build"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        with _build_trigger_lock:
            st = _load_build_status()
            st["pid"] = proc.pid
            _save_build_status(st)
        out, err = proc.communicate()
        finished = datetime.now(timezone.utc).isoformat()
        if proc.returncode == 0:
            return {"status": "done", "started_at": started, "finished_at": finished}
        return {"status": "error", "started_at": started, "finished_at": finished,
                "error": (err or out or "unknown error")[-500:]}
    except Exception as e:
        return {"status": "error", "started_at": started,
                "finished_at": datetime.now(timezone.utc).isoformat(), "error": str(e)}


def _build_loop(started: str) -> None:
    while True:
        result = _run_build_once(started)
        # Deciding to stop and publishing the final status are one step, under
        # the same lock `_trigger_build` takes — otherwise a commit could land
        # between them, see "running", ask for a rerun, and never get one.
        with _build_trigger_lock:
            if not _load_build_status().get("rerun"):
                _save_build_status(result)
                break
            started = datetime.now(timezone.utc).isoformat()
            _save_build_status({"status": "running", "started_at": started})
    if result.get("status") == "done":
        _refresh_odds()


# Playoff odds and fair value (the /finances Market tab) read the build's standings, so
# they are refreshed after a clean build instead of waiting for the hourly
# timer. The script takes its own lock, so this and the timer never overlap.
def _refresh_odds() -> None:
    odds_refresh.run_now()


def _trigger_build() -> bool:
    """Make sure a build that includes everything on disk now will run.

    Starts one, or — when one is already running — asks it to go round again
    when it finishes. That build read the raw files before this commit was
    written, so without the rerun the game would wait for the next commit,
    which for the last game of a night is the next day. Returns True either
    way: the caller's data will be built.
    """
    # The check and the "claim it" write have to happen as one step — two
    # requests landing close together must not both read "not running" and
    # both spawn a build.
    with _build_trigger_lock:
        status = _load_build_status()
        if _build_is_live(status):
            if not status.get("rerun"):
                status["rerun"] = True
                _save_build_status(status)
            return True
        started = datetime.now(timezone.utc).isoformat()
        _save_build_status({"status": "running", "started_at": started})

    threading.Thread(target=_build_loop, args=(started,), daemon=True).start()
    return True


# ── Duplicate detection ───────────────────────────────────────────────────────

def _game_teams(home: str, away: str) -> frozenset:
    return frozenset({home.upper(), away.upper()})


def _game_in_data(date: str, home_team: str, away_team: str, season: str, game_type: str) -> bool:
    path = allstats_path(season, game_type)
    if not path.exists():
        return False
    _, rows = read_csv(path)
    teams = _game_teams(home_team, away_team)
    for r in rows:
        if r.get("DATE", "").strip() != date:
            continue
        t = r.get("TEAM", "").strip()
        o = r.get("OPP", "").strip().lstrip("@")
        if _game_teams(t, o) == teams:
            return True
    return False


def _game_in_pending_screenshots(date: str, home_team: str, away_team: str) -> bool:
    return shots.find_pending(date, home_team, away_team) is not None


def _game_in_manual_queue(date: str, home_team: str, away_team: str) -> bool:
    with _manual_queue_lock:
        if not MANUAL_QUEUE_FILE.exists():
            return False
        try:
            queue = json.loads(MANUAL_QUEUE_FILE.read_text())
        except Exception:
            # A corrupt queue would hide every queued game; say so.
            logger.warning("unreadable %s; treating as empty", MANUAL_QUEUE_FILE, exc_info=True)
            return False
    teams = _game_teams(home_team, away_team)
    return any(
        q.get("date") == date and _game_teams(q.get("home_team", ""), q.get("away_team", "")) == teams
        for q in queue
    )


def _remove_from_manual_queue(date: str, home_team: str, away_team: str):
    with _manual_queue_lock:
        if not MANUAL_QUEUE_FILE.exists():
            return
        try:
            queue = json.loads(MANUAL_QUEUE_FILE.read_text())
        except Exception:
            logger.warning("unreadable %s; nothing removed", MANUAL_QUEUE_FILE, exc_info=True)
            return
        teams = _game_teams(home_team, away_team)
        queue = [q for q in queue if not (
            q.get("date") == date and
            _game_teams(q.get("home_team", ""), q.get("away_team", "")) == teams
        )]
        _save_json(MANUAL_QUEUE_FILE, queue)


# ── Pydantic models ───────────────────────────────────────────────────────────

class BoxscorePlayerRow(BaseModel):
    # Informational only. The PLAYER written to the file is the bio's name for
    # `slug` — see `_resolve_players`.
    player: str = ""
    slug: str
    min: int
    pts: int
    reb: int
    oreb: int
    dreb: int
    ast: int
    stl: int
    blk: int
    tov: int
    pf: int
    fgm: int
    fga: int
    tpm: int
    tpa: int
    ftm: int
    fta: int


class BoxscoreCommitRequest(BaseModel):
    date: str
    home_team: str
    away_team: str
    season: str
    game_type: str
    home_pts: int
    away_pts: int
    game_num: Optional[int] = None
    round_num: Optional[int] = None
    home_rows: list[BoxscorePlayerRow]
    away_rows: list[BoxscorePlayerRow]
    skip_build: bool = False
    skip_reward: bool = False


class BoxscoreQueueRequest(BaseModel):
    date: str
    home_team: str
    away_team: str
    season: str
    game_type: str


# ── Commit checks ─────────────────────────────────────────────────────────────

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
GAME_TYPES = ("REG", "PLAYOFF")


def _check_game_meta(date: str, season: str, game_type: str) -> str:
    """422 unless the date, season and game type agree. Returns the game type
    upper-cased.

    The season is not taken on trust. Which file a game goes into follows the
    season, and while that season's file exists nothing else would notice a
    wrong one: a 26-27 game sent as "25-26" would append to last season's file,
    which can't be undone through the API. So it must be the season the date
    falls in, on the same clock everything else uses.
    """
    if not _DATE_RE.match(date or ""):
        raise HTTPException(status_code=422, detail=f"Date {date!r} is not YYYY-MM-DD.")
    try:
        want = season_clock.season_for_date(date)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Date {date!r} is not a real date.")
    gt = (game_type or "").upper()
    if gt not in GAME_TYPES:
        raise HTTPException(status_code=422,
                            detail=f"Game type {game_type!r} must be REG or PLAYOFF.")
    if season != want:
        raise HTTPException(status_code=422,
                            detail=f"{date} is in the {want} season, not {season}.")
    return gt


def _resolve_players(body: "BoxscoreCommitRequest", bios: dict) -> dict[str, str]:
    """slug -> the name to write, or 422 listing every slug that won't do.

    The raw files key players by name, and the name used to be whatever the
    caller typed. Every case of one player's line filed under another's name
    came in that way, and once written it reads as a perfectly legal line. Now
    the slug must be a real bio, the name comes from that bio, and no player
    can appear twice in one game, on either side.
    """
    problems, names, seen = [], {}, {}
    for team, rows in ((body.home_team.upper(), body.home_rows),
                       (body.away_team.upper(), body.away_rows)):
        for r in rows:
            label = f"{r.slug!r}" + (f" ({r.player})" if r.player else "")
            name = (bios.get(r.slug) or {}).get("name", "").strip()
            if not name:
                problems.append(f"{team}: {label} is not a player bio — create the bio first")
                continue
            if r.slug in seen:
                problems.append(f"{name} is listed twice ({seen[r.slug]} and {team})")
                continue
            seen[r.slug] = team
            names[r.slug] = name
    if problems:
        raise HTTPException(status_code=422, detail="Box score refused: " + "; ".join(problems))
    return names


def _game_findings(filename: str, rows: list[dict], home_team: str, away_team: str) -> list[str]:
    """Everything wrong with one game's rows, using the same checks the weekly
    integrity job runs over the whole corpus — so a game that would be flagged
    next week is refused now instead. Plus the two that need both teams: the
    same number of overtimes, and no player past the game's length."""
    out = [str(f) for f in stats_checks.check_rows(filename, rows)
           + stats_checks.check_games(filename, rows)]
    minutes = {t: sum(int(r["M"]) for r in rows if r["TEAM"] == t) for t in (home_team, away_team)}
    ots = {t: stats_checks.overtimes(m) for t, m in minutes.items()}
    if None not in ots.values():
        if ots[home_team] != ots[away_team]:
            out.append(f"overtime mismatch: {home_team} minutes imply {ots[home_team]} OT, "
                       f"{away_team} minutes imply {ots[away_team]}")
        else:
            cap = 48 + 5 * ots[home_team]
            out += [f"too many minutes: {r['TEAM']} {r['PLAYER']} played {r['M']}, "
                    f"the game was {cap}" for r in rows if int(r["M"]) > cap]
    return out


def _is_cup_final(date: str, home_team: str, away_team: str, season: str) -> bool:
    """Whether the schedule names this game the NBA Cup final.

    Read the way `nba-cup.js` reads a note: it mentions the Cup, isn't a
    quarterfinal or semifinal, and says final(s) or championship. The
    semifinals ("NBN Cup Semi Finals") do count, as in the NBA; only the final
    doesn't.
    """
    from .schedule import _load as load_schedule
    for g in load_schedule(season).get("games", []):
        if g.get("date") != date or {g.get("home_team"), g.get("away_team")} != {home_team, away_team}:
            continue
        note = (g.get("note") or "").lower()
        if ("cup" in note and "quarter" not in note and "semi" not in note
                and re.search(r"\bfinals?\b|championship", note)):
            return True
    return False


# ── Routes ────────────────────────────────────────────────────────────────────

@router.post("/api/boxscore/commit")
def commit_boxscore(body: BoxscoreCommitRequest, info: dict = Depends(require_any_role("rosters", "stats"))):
    home_team = body.home_team.upper()
    away_team = body.away_team.upper()
    if home_team not in VALID_TEAMS or away_team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail="Invalid team abbreviation")
    if home_team == away_team:
        raise HTTPException(status_code=422, detail="A team cannot play itself")
    game_type = _check_game_meta(body.date, body.season, body.game_type)
    is_playoff = game_type == "PLAYOFF"

    if _game_in_data(body.date, home_team, away_team, body.season, game_type):
        raise HTTPException(status_code=409, detail=f"{home_team} vs {away_team} on {body.date} is already committed.")

    bios = json.loads(PLAYER_BIOS_FILE.read_text()) if PLAYER_BIOS_FILE.exists() else {}
    names = _resolve_players(body, bios)

    new_rows = []
    for r in body.home_rows:
        new_rows.append(_build_allstats_row(
            home_team, away_team, body.date, names[r.slug], r.slug,
            r.min, r.pts, r.reb, r.oreb, r.dreb,
            r.ast, r.stl, r.blk, r.tov, r.pf,
            r.fgm, r.fga, r.tpm, r.tpa, r.ftm, r.fta,
            body.home_pts, body.away_pts,
            "W" if body.home_pts > body.away_pts else "L",
            game_type, body.game_num, body.round_num, bios,
        ))
    for r in body.away_rows:
        new_rows.append(_build_allstats_row(
            away_team, f"@{home_team}", body.date, names[r.slug], r.slug,
            r.min, r.pts, r.reb, r.oreb, r.dreb,
            r.ast, r.stl, r.blk, r.tov, r.pf,
            r.fgm, r.fga, r.tpm, r.tpa, r.ftm, r.fta,
            body.away_pts, body.home_pts,
            "W" if body.away_pts > body.home_pts else "L",
            game_type, body.game_num, body.round_num, bios,
        ))

    if not is_playoff and _is_cup_final(body.date, home_team, away_team, body.season):
        # Played and box-scored like any regular-season game, but it counts for
        # nothing (stats_build.pipeline.counts). Tagged from the schedule so
        # whoever commits the final doesn't have to know.
        for row in new_rows:
            row["gametype"] = "CUP"

    path = allstats_path(body.season, game_type)
    findings = _game_findings(path.name, new_rows, home_team, away_team)
    if findings:
        raise HTTPException(status_code=422, detail=f"Box score refused, {len(findings)} "
                            f"problem{'s' if len(findings) != 1 else ''}: " + "; ".join(findings))

    # The first game of a season, and the first game of a postseason, arrive
    # before their raw file exists — the season clock rolls in July and nothing
    # else creates one. Create it here from the previous season's header rather
    # than 404ing, which is what used to happen and which no amount of parsing
    # on the caller's side could get past. `allstats_files` refuses if the
    # previous season is missing too (an unmounted data dir), and only the
    # current season is ever created: a commit against some older season whose
    # file is absent is a mistake, not a rollover. This runs after the checks,
    # so a refused game never creates a file.
    if not path.exists():
        if body.season != _current_league_year():
            raise HTTPException(
                status_code=404,
                detail=f"Allstats file not found: {path.name}. Only the current "
                       f"season's file is created on demand.")
        try:
            path, created = allstats_files.ensure_season_file(
                DATA_DIR, body.season, game_type)
        except (allstats_files.RawFileMissing, ValueError) as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        if created:
            logger.info("Created %s for the first game of %s", path.name, body.season)

    _, existing = read_csv(path)
    expected_headers = PLAYOFF_ALLSTATS_HEADERS if is_playoff else REG_ALLSTATS_HEADERS

    # Through the guard, never write_csv directly: this is the one write path to
    # the files that cannot be rebuilt, and it must only ever append.
    try:
        write_allstats(path, expected_headers, existing + new_rows)
    except AllstatsGuardError as exc:
        logger.error("Refused box score write: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))
    _remove_from_manual_queue(body.date, home_team, away_team)

    # The screenshots are kept only 14 days after this, so this line is the
    # lasting answer to "where did this game come from?". Never raises.
    record_commit(
        season=body.season, date=body.date, game_type=game_type,
        home_team=home_team, away_team=away_team,
        home_pts=body.home_pts, away_pts=body.away_pts,
        rows_added=len(new_rows), file_rows_after=len(existing) + len(new_rows),
        filename=path.name, committed_by=info.get("name", "unknown"),
    )
    # Who started, from each team's entered coaching settings. Never raises.
    game_starters.record_game(
        date=body.date, season=body.season, game_type=game_type,
        home_team=home_team, away_team=away_team,
        home_rows=[{"slug": r.slug, "min": r.min} for r in body.home_rows],
        away_rows=[{"slug": r.slug, "min": r.min} for r in body.away_rows],
    )
    # Read before the archive below, which removes the pending item. A game that
    # came in as screenshots was paid on upload; a typed-in one is paid here.
    paid_on_upload = shots.paid_on_upload(body.date, home_team, away_team)
    # After the provenance line, which reads the pending upload to find who
    # sent it. Moves the screenshots out of the parse queue. Never raises.
    shots.archive_for_game(body.date, home_team, away_team)

    if body.skip_reward or paid_on_upload:
        reward, new_bal = 0.0, 0.0
    else:
        reward, new_bal = _award_submission_reward(info["name"])

    # A day's last box score makes its Pick'em winner payable. Never raises.
    _settle_pickem(body.season)
    # A day finished by typed-in box scores (no screenshots) still clears its
    # "needs screenshots" inbox messages. Never raises.
    _notify_if_day_ready(body.date, body.season)

    logger.info("[%s] POST boxscore/commit — %s vs %s on %s (%d rows, +NB¥%.2f)", info.get("name"), home_team, away_team, body.date, len(new_rows), reward)
    building = False if body.skip_build else _trigger_build()
    return {"ok": True, "rows_added": len(new_rows), "building": building, "nbyen_reward": reward, "nbyen_balance": new_bal}


@router.get("/api/boxscores/dates")
def get_boxscore_dates(season: str = Query(default=None)):
    if season is None:
        season = _current_league_year()
    reg_path = allstats_path(season, "REG")
    po_path = allstats_path(season, "PLAYOFF")
    dates: set[str] = set()
    for path in (reg_path, po_path):
        if not path.exists():
            continue
        _, rows = read_csv(path)
        for r in rows:
            d = r.get("DATE", "").strip()
            if d:
                dates.add(d)
    return sorted(dates, reverse=True)


def _all_allstats_paths() -> list:
    paths = []
    for p in sorted(DATA_DIR.glob("allstats-??-??.csv")):
        paths.append((p, "REG"))
    for p in sorted(DATA_DIR.glob("allstats-playoffs-??.csv")):
        paths.append((p, "PLAYOFF"))
    return paths


# The compact game index, one entry per allstats file: path -> (mtime, games).
# A request for any set of seasons is put together from these, and a file is
# re-read only when a committed box score bumps its mtime. This used to hold a
# single entry for the whole requested set, so every single-season request
# (the homepage makes several) threw away the all-seasons index and the next
# team page re-read every file: about 2s alone, 7s+ among that page's other
# requests, on the API's one CPU (measured 2026-12-21).
_GAME_INDEX_CACHE: dict[str, tuple[int, list[dict]]] = {}
# The last few combined, sorted lists, keyed by their files' (path, mtime).
# They share the per-file game dicts, so each costs only its list.
_GAME_INDEX_COMBINED: dict[tuple, list[dict]] = {}
_GAME_INDEX_COMBINED_MAX = 4


def _ot_periods(minutes: int) -> int:
    """Overtime periods from one side's summed minutes: 240 is regulation,
    each overtime adds 25 (five players, five minutes). The box scores have
    no period column, so this is the only place OT is visible."""
    return max(0, round((minutes - 240) / 25))


def _build_game_index(paths: list) -> list[dict]:
    seen: dict[tuple, dict] = {}
    minutes: dict[tuple, dict[str, int]] = {}
    for path, gtype in paths:
        if not path.exists():
            continue
        _, rows = read_csv(path)
        for r in rows:
            date = r.get("DATE", "").strip()
            team = r.get("TEAM", "").strip()
            opp_field = r.get("OPP", "").strip()
            opp_raw = r.get("OPP_RAW", opp_field).strip().lstrip("@")
            if not date or not team or not opp_raw:
                continue
            is_home = not opp_field.startswith("@")
            key = (date, team, opp_raw) if is_home else (date, opp_raw, team)
            try:
                mins = int(r.get("M", 0) or 0)
            except ValueError:
                mins = 0
            side = minutes.setdefault(key, {})
            side[team] = side.get(team, 0) + mins
            if key in seen:
                continue
            try:
                team_pts = int(r.get("TEAM_PTS", 0) or 0)
                opp_pts = int(r.get("OPP_TEAM_PTS", 0) or 0)
            except ValueError:
                team_pts, opp_pts = 0, 0
            seen[key] = {
                "date": date,
                "home_team": key[1],
                "away_team": key[2],
                "home_score": team_pts if is_home else opp_pts,
                "away_score": opp_pts if is_home else team_pts,
                "gametype": r.get("gametype", gtype),
                "season": r.get("SEASON", "").strip(),
            }
    for key, g in seen.items():
        g["ot"] = _ot_periods(max(minutes.get(key, {}).values(), default=0))
    return sorted(seen.values(), key=lambda g: g["date"], reverse=True)


@router.get("/api/boxscores/games")
def get_boxscore_games(season: str = Query(default=None), team: str = Query(default=None)):
    """Compact game index. Cached by file mtime; optionally filtered by team."""
    if season:
        paths = [(allstats_path(season, "REG"), "REG"), (allstats_path(season, "PLAYOFF"), "PLAYOFF")]
    else:
        paths = _all_allstats_paths()

    key, parts = [], []
    for p, gtype in paths:
        if not p.exists():
            continue
        mtime = p.stat().st_mtime_ns
        hit = _GAME_INDEX_CACHE.get(str(p))
        if hit is None or hit[0] != mtime:
            hit = (mtime, _build_game_index([(p, gtype)]))
            _GAME_INDEX_CACHE[str(p)] = hit
        key.append((str(p), mtime))
        parts.append(hit[1])
    key = tuple(key)
    games = _GAME_INDEX_COMBINED.get(key)
    if games is None:
        # Stable sort over the files in order: the same order one combined
        # build gave.
        games = sorted((g for part in parts for g in part),
                       key=lambda g: g["date"], reverse=True)
        if len(_GAME_INDEX_COMBINED) >= _GAME_INDEX_COMBINED_MAX:
            _GAME_INDEX_COMBINED.pop(next(iter(_GAME_INDEX_COMBINED)))
        _GAME_INDEX_COMBINED[key] = games

    if team:
        team = team.upper()
        games = [g for g in games if g["home_team"] == team or g["away_team"] == team]
    return games


# (bios object, index): the index built from the shared bios parse, rebuilt
# only when that parse is (a new object after any write to the file). Holding
# the object keeps the `is` comparison below sound.
_NAME_INDEX: list = [None, None]


def _bios_by_name(bios: dict | None = None) -> dict[str, tuple[str, str]]:
    """Upper-cased bio name -> (slug, photo_url).

    The raw box score rows carry a name and no slug, so this is how a line is
    tied back to its player. Same match `get_player_gamelog` makes, in the
    other direction. Reads the shared bios unless given some, and keeps the
    index until they change. Read-only: never mutate the result.
    """
    bios = player_bios_shared() if bios is None else bios
    if _NAME_INDEX[0] is bios:
        return _NAME_INDEX[1]
    out = {}
    for slug, bio in bios.items():
        name = (bio.get("name") or "").strip().upper()
        if name:
            out.setdefault(name, (slug, bio.get("photo_url") or ""))
    _NAME_INDEX[:] = [bios, out]
    return out


def _boxscore_player_row(r: dict, bios: dict[str, tuple[str, str]]) -> dict:
    slug, photo = bios.get(r.get("PLAYER", "").strip().upper(), ("", ""))
    def iv(k): return int(r.get(k, 0) or 0)
    def fv(k):
        v = r.get(k, "")
        try: return round(float(v), 3)
        except (ValueError, TypeError): return None
    return {
        "player": r.get("PLAYER", ""),
        "slug": slug,
        "photo_url": photo,
        "min": iv("M"),
        "pts": iv("P"),
        "reb": iv("R"),
        "oreb": iv("OR"),
        "dreb": iv("DR"),
        "ast": iv("A"),
        "stl": iv("S"),
        "blk": iv("B"),
        "tov": iv("TO"),
        "pf": iv("PF"),
        "fgm": iv("FGM"),
        "fga": iv("FGA"),
        "tpm": iv("3PM"),
        "tpa": iv("3PA"),
        "ftm": iv("FTM"),
        "fta": iv("FTA"),
        "fgpct": fv("FGPCT"),
        "tppct": fv("3PPCT"),
        "ftpct": fv("FTPCT"),
    }


@router.get("/api/boxscores")
def get_boxscores(date: str = Query(...), season: str = Query(default=None)):
    if season is None:
        season = _current_league_year()
    reg_path = allstats_path(season, "REG")
    po_path = allstats_path(season, "PLAYOFF")

    all_rows: list[dict] = []
    for path in (reg_path, po_path):
        if not path.exists():
            continue
        _, rows = read_csv(path)
        all_rows.extend(r for r in rows if r.get("DATE", "").strip() == date)

    bios = _bios_by_name()
    return [_with_attendance(g, date) for g in _group_games(all_rows, bios)]


def _group_games(rows: list[dict], bios: dict) -> list[dict]:
    """One game per pair of teams, home being the side whose rows carry no `@`.

    19 regular-season games (20-21 to 25-26) have an `@` on both sides or on
    neither. Keying a game by (home, away) split each of those into two half
    games with an empty side, so a game is keyed by its two teams and only then
    told home from away. When the rows can't say, the teams go alphabetically
    and `home_known` is False; nothing on file says which side was home.
    """
    by_pair: dict[frozenset, dict] = {}
    for r in rows:
        team = r.get("TEAM", "").strip()
        opp_field = r.get("OPP", "").strip()
        opp = r.get("OPP_RAW", opp_field).strip().lstrip("@")
        if not team or not opp or team == opp:
            continue
        g = by_pair.setdefault(frozenset((team, opp)), {
            "gametype": r.get("gametype", "REG"), "away": set(), "rows": {}})
        if opp_field.startswith("@"):
            g["away"].add(team)
        g["rows"].setdefault(team, []).append(r)

    games = []
    for pair, g in by_pair.items():
        a, b = sorted(pair)
        if len(g["away"]) == 1:
            away = next(iter(g["away"]))
            home, known = (b if away == a else a), True
        elif len(g["rows"]) == 1 and not g["away"]:
            # Only one side has rows, and they say home.
            home = next(iter(g["rows"]))
            away, known = (b if home == a else a), True
        else:
            home, away, known = a, b, False
        out = {"home_team": home, "away_team": away, "home_score": None,
               "away_score": None, "gametype": g["gametype"], "home_known": known,
               "home_players": [], "away_players": []}
        for side, team in (("home", home), ("away", away)):
            for r in g["rows"].get(team, []):
                if out[f"{side}_score"] is None:
                    try:
                        out[f"{side}_score"] = int(r.get("TEAM_PTS", 0) or 0)
                    except ValueError:
                        out[f"{side}_score"] = 0
                out[f"{side}_players"].append(_boxscore_player_row(r, bios))
        # A side with no rows still has a score: the other side's OPP_TEAM_PTS.
        for side, other in (("home", away), ("away", home)):
            if out[f"{side}_score"] is None and g["rows"].get(other):
                try:
                    out[f"{side}_score"] = int(g["rows"][other][0].get("OPP_TEAM_PTS", 0) or 0)
                except ValueError:
                    out[f"{side}_score"] = 0
        games.append(out)
    return sorted(games, key=lambda g: (g["home_team"], g["away_team"]))


# The Front Office Ledger's crowd for each game (stats_build/finances.py, run
# by the build). Flavor: a game the ledger hasn't seen yet just has none.
ATTENDANCE_CSV = DERIVED_DIR / "data" / "franchise-attendance.csv"
_attendance_cache: dict = {"mtime": None, "by_game": {}}


def _attendance_index() -> dict:
    try:
        mtime = ATTENDANCE_CSV.stat().st_mtime
    except OSError:
        return {}
    if _attendance_cache["mtime"] != mtime:
        _, rows = read_csv(ATTENDANCE_CSV)
        _attendance_cache["by_game"] = {
            (r["DATE"], frozenset((r["HOME"], r["AWAY"]))): r for r in rows}
        _attendance_cache["mtime"] = mtime
    return _attendance_cache["by_game"]


def _with_attendance(g: dict, date: str) -> dict:
    r = _attendance_index().get((date, frozenset((g["home_team"], g["away_team"]))))
    if r:
        try:
            g["attendance"] = {"count": int(r["ATTENDANCE"]), "sellout": r["SELLOUT"] == "TRUE",
                               "arena": None if r.get("ARENA") in ("", "NA", None) else r["ARENA"]}
        except (KeyError, ValueError):
            pass
    return g


def _gamelog_row(r: dict, season: str) -> dict:
    def iv(k): return int(r.get(k, 0) or 0)
    def fv(k):
        v = r.get(k, "")
        try: return round(float(v), 3)
        except (ValueError, TypeError): return None
    opp = r.get("OPP", "").strip()
    return {
        "date": r.get("DATE", ""),
        "season": season,
        "team": r.get("TEAM", "").strip(),
        "opp": opp,
        "opp_raw": r.get("OPP_RAW", opp.lstrip("@")).strip(),
        "home": not opp.startswith("@"),
        "wl": r.get("WL", "").strip(),
        "team_pts": iv("TEAM_PTS"),
        "opp_pts": iv("OPP_TEAM_PTS"),
        "min": iv("M"),
        "pts": iv("P"),
        "reb": iv("R"),
        "oreb": iv("OR"),
        "dreb": iv("DR"),
        "ast": iv("A"),
        "stl": iv("S"),
        "blk": iv("B"),
        "tov": iv("TO"),
        "pf": iv("PF"),
        "fgm": iv("FGM"),
        "fga": iv("FGA"),
        "tpm": iv("3PM"),
        "tpa": iv("3PA"),
        "ftm": iv("FTM"),
        "fta": iv("FTA"),
        "fgpct": fv("FGPCT"),
        "tppct": fv("3PPCT"),
        "ftpct": fv("FTPCT"),
        "td": r.get("TD", "0") == "1",
        "gametype": r.get("gametype", "REG"),
    }


# path -> ((inode, mtime_ns, size), headers, {PLAYER upper: row byte offsets}).
# One entry per raw file, rebuilt only when that file changes: a closed season
# is read once per process, the current one once per commit. The gamelog used
# to parse every file (157k rows) on each request, 1.4s with the GIL held.
#
# Only where each row starts is kept, and a request reads its own player's
# rows off disk. Holding the rows themselves cost 252 MB as dicts, then 56 MB
# as interned tuples (2026-11-15), on a 2 GB box; the offsets are about 1 MB.
_GAMELOG_INDEX: dict = {}
_gamelog_index_lock = threading.Lock()


def _csv_lines(f):
    """The rest of a binary file as text lines, leaving f.tell() usable."""
    return (line.decode("utf-8") for line in iter(f.readline, b""))


def _player_rows(path, name: str) -> list[dict]:
    """One player's rows from one raw file, without building anyone else's."""
    # The index is matched to this open file, not to the path: a commit swaps
    # the file underneath, and old offsets into a new file would be garbage.
    with path.open("rb") as f:
        headers, index = _gamelog_index(path, f)
        rows = []
        for offset in index.get(name, ()):
            f.seek(offset)
            vals = next(csv.reader(_csv_lines(f)))
            rows.append(dict(zip_longest(headers, vals[:len(headers)])))
        return rows


def _gamelog_index(path, f) -> tuple[tuple, dict]:
    st = os.fstat(f.fileno())
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    hit = _GAMELOG_INDEX.get(str(path))
    if hit is not None and hit[0] == sig:
        return hit[1], hit[2]
    with _gamelog_index_lock:
        hit = _GAMELOG_INDEX.get(str(path))
        if hit is not None and hit[0] == sig:
            return hit[1], hit[2]
        headers, out = _build_gamelog_index(f)
        _GAMELOG_INDEX[str(path)] = (sig, headers, out)
        return headers, out


def _build_gamelog_index(f) -> tuple[tuple, dict]:
    f.seek(0)
    reader = csv.reader(_csv_lines(f))
    headers = tuple(next(reader, ()))
    out: dict = {}
    if "PLAYER" not in headers:
        return headers, out
    col = headers.index("PLAYER")
    offset = f.tell()
    for vals in reader:
        if len(vals) > col:
            out.setdefault(vals[col].strip().upper(), array("I")).append(offset)
        offset = f.tell()
    return headers, out


def _gamelog_files() -> list:
    """(path, season) for every raw file, regular seasons then playoffs."""
    files = []
    for path in sorted(DATA_DIR.glob("allstats-??-??.csv")):
        files.append((path, path.stem[len("allstats-"):]))
    for path in sorted(DATA_DIR.glob("allstats-playoffs-??.csv")):
        end_yr = path.stem[len("allstats-playoffs-"):]
        start_yr = str(int(end_yr) - 1).zfill(2)[-2:]
        files.append((path, f"{start_yr}-{end_yr}"))
    return files


@router.get("/api/players/{slug}/gamelog")
def get_player_gamelog(slug: str):
    bios = player_bios_shared()
    bio = bios.get(slug)
    if not bio:
        raise HTTPException(status_code=404, detail="Player not found")
    player_name = (bio.get("name") or "").strip().upper()
    if not player_name:
        raise HTTPException(status_code=404, detail="Player has no name")

    results = []
    for path, season in _gamelog_files():
        for r in _player_rows(path, player_name):
            if played(r):       # a 0-minute bench row isn't a game
                results.append(_gamelog_row(r, season))

    results.sort(key=lambda r: r["date"], reverse=True)
    return results


# (path, mtime_ns) -> {team: {name: season line}}. One season's regular-season
# file, read once per change rather than once per request. The finished lines
# are kept, not the rows behind them, which were 14 MB by December.
_TEAM_LINES_CACHE: dict = {}


def _team_lines_by_player(path) -> dict:
    key = (str(path), path.stat().st_mtime_ns if path.exists() else None)
    hit = _TEAM_LINES_CACHE.get(key)
    if hit is not None:
        return hit
    games: dict = {}
    if path.exists():
        _, rows = read_csv(path)
        for r in rows:
            team = r.get("TEAM", "").strip().upper()
            name = r.get("PLAYER", "").strip().upper()
            if team and name:
                games.setdefault(team, {}).setdefault(name, []).append(r)
    out = {team: {name: _season_line(sorted(rs, key=lambda r: r.get("DATE", ""), reverse=True))
                  for name, rs in players.items()}
           for team, players in games.items()}
    _TEAM_LINES_CACHE.clear()  # only the latest file state is worth keeping
    _TEAM_LINES_CACHE[key] = out
    return out


def _season_line(games: list[dict]) -> dict:
    def tot(k): return sum(int(r.get(k, 0) or 0) for r in games)
    n = len(games)
    fga = tot("FGA")
    return {
        "gp": n,
        "min": round(tot("M") / n, 1),
        "pts": round(tot("P") / n, 1),
        "reb": round(tot("R") / n, 1),
        "ast": round(tot("A") / n, 1),
        "stl": round(tot("S") / n, 1),
        "blk": round(tot("B") / n, 1),
        "fg_pct": round(tot("FGM") / fga, 3) if fga else None,
        # Newest first, as the rows are sorted.
        "last5_pts": [int(r.get("P", 0) or 0) for r in games[:5]],
    }


def team_season_lines(team: str, season: str | None = None, bios: dict | None = None) -> dict:
    """slug -> per-game line for `team` this season. The endpoint below and
    the homepage bundle (`routers/home.py`) both read it."""
    season = season or _current_league_year()
    players = _team_lines_by_player(allstats_path(season, "REG")).get(team.upper(), {})
    names = _bios_by_name(bios)
    out = {}
    for name, line in players.items():
        slug = names.get(name, ("", ""))[0]
        if slug:
            out[slug] = line
    return out


@router.get("/api/teams/{team}/season-lines")
def get_team_season_lines(team: str, season: str = Query(default=None)):
    """Per-game regular-season line for everyone who has played for `team`
    this season, keyed by slug: the homepage team card's Starting 5 in one
    request, instead of a full-career gamelog per starter.

    Games with this team only, so a player traded in mid-season shows his
    line here, not his season. Rows whose name matches no bio are left out.
    """
    season = season or _current_league_year()
    return {"team": team.upper(), "season": season, "players": team_season_lines(team, season)}


@router.get("/api/build/status")
def get_build_status():
    return _read_build_status()


@router.post("/api/build/trigger")
def trigger_build(info: dict = Depends(require_role("stats"))):
    building = _trigger_build()
    logger.info("[%s] POST build/trigger (started=%s)", info.get("name"), building)
    return {"ok": True, "building": building}


def _notify_if_day_ready(date: str, season: str) -> None:
    """Tell whoever parses once every game on `date` has both sides in."""
    try:
        entered = [frozenset({g["home_team"], g["away_team"]})
                   for g in get_boxscore_games(season=season, team=None) if g["date"] == date]
        ready = [frozenset({m["home_team"], m["away_team"]})
                 for _, m in shots._items(PENDING_BOXSCORES_DIR)
                 if m.get("date") == date and shots.is_ready(m)]
        game_day_notify.maybe_day_ready(date, season, entered, ready)
        # A finished night's results go to #standings-and-stats. Never raises.
        results_post.maybe_post_night(date, season, set(entered))
    except Exception as exc:
        logger.warning("day-ready check failed for %s: %s", date, exc)
    fo_hooks.scores_entered(date, season)


async def _read_image(upload: UploadFile, label: str) -> tuple[bytes, str]:
    data = await upload.read()
    if len(data) > shots.MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail=f"The {label} screenshot is over 15MB.")
    return data, _checked_image_ext(data, label)


def _check_game_open(date: str, home_team: str, away_team: str, season: str, game_type: str) -> str:
    """422/409 unless this game can still be uploaded. Returns the game type
    upper-cased. The date and season are checked here, at upload, so a wrong
    season is caught by whoever can see the game rather than at parse time."""
    if home_team not in VALID_TEAMS or away_team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail="Invalid team abbreviation")
    if home_team == away_team:
        raise HTTPException(status_code=422, detail="A team cannot play itself")
    game_type = _check_game_meta(date, season, game_type)
    if _game_in_data(date, home_team, away_team, season, game_type):
        raise HTTPException(status_code=409, detail=f"{home_team} vs {away_team} on {date} is already committed.")
    if _game_in_manual_queue(date, home_team, away_team):
        raise HTTPException(status_code=409, detail=f"A manual entry is already queued for {home_team} vs {away_team} on {date}.")
    return game_type


@router.post("/api/boxscore/upload")
async def upload_boxscore(
    home_image: UploadFile = File(...),
    away_image: UploadFile = File(...),
    date: str = Form(...),
    home_team: str = Form(...),
    away_team: str = Form(...),
    season: str = Form(...),
    game_type: str = Form(...),
    game_num: Optional[int] = Form(None),
    round_num: Optional[int] = Form(None),
    info: dict = Depends(require_any_role("rosters", "stats")),
):
    """Both sides of a game in one request — the manual submit page's form.
    The Stats dashboard uploads a side at a time through /upload/side."""
    home_team = home_team.upper()
    away_team = away_team.upper()
    game_type = _check_game_open(date, home_team, away_team, season, game_type)
    if _game_in_pending_screenshots(date, home_team, away_team):
        raise HTTPException(status_code=409, detail=f"A screenshot is already pending for {home_team} vs {away_team} on {date}.")

    home_bytes, home_ext = await _read_image(home_image, "home")
    away_bytes, away_ext = await _read_image(away_image, "away")

    with shots.shots_lock:
        item_dir, meta = shots.new_item(
            date=date, home_team=home_team, away_team=away_team, season=season,
            game_type=game_type, game_num=game_num, round_num=round_num,
            uploaded_by=info.get("name"))
        shots.add_image(item_dir, meta, "home", home_bytes, home_ext, info.get("name"))
        shots.add_image(item_dir, meta, "away", away_bytes, away_ext, info.get("name"))
        meta["rewarded"] = list(shots.SIDES)
        shots._write_meta(item_dir, meta)
    item_id = meta["id"]

    reward, new_bal = _award_submission_reward(info["name"])
    logger.info("[%s] POST boxscore/upload — %s vs %s on %s (id=%s, +NB¥%.2f)", info.get("name"), home_team, away_team, date, item_id, reward)
    _notify_if_day_ready(date, season)
    return {"ok": True, "id": item_id, "nbyen_reward": reward, "nbyen_balance": new_bal}


@router.post("/api/boxscore/upload/side")
async def upload_boxscore_side(
    image: UploadFile = File(...),
    team: str = Form(...),
    date: str = Form(...),
    home_team: str = Form(...),
    away_team: str = Form(...),
    season: str = Form(...),
    game_type: str = Form("REG"),
    game_num: Optional[int] = Form(None),
    round_num: Optional[int] = Form(None),
    info: dict = Depends(require_any_role("rosters", "stats")),
):
    """One screenshot for one team's side of a game. The first side to arrive
    creates the game's pending item; the other side, and any extra images for
    a long bench, are added to it. See routers/boxscore_shots.py."""
    team = team.upper()
    home_team = home_team.upper()
    away_team = away_team.upper()
    game_type = _check_game_open(date, home_team, away_team, season, game_type)
    if team not in (home_team, away_team):
        raise HTTPException(status_code=422, detail=f"{team} is not in {away_team} @ {home_team}")
    data, ext = await _read_image(image, team)

    first_for_side = False
    with shots.shots_lock:
        found = shots.find_pending(date, home_team, away_team)
        if found:
            item_dir, meta = found
        else:
            item_dir, meta = shots.new_item(
                date=date, home_team=home_team, away_team=away_team, season=season,
                game_type=game_type, game_num=game_num, round_num=round_num,
                uploaded_by=info.get("name"))
        # The side comes from the item's own orientation, not the caller's.
        side = "home" if team == meta["home_team"] else "away"
        if len(shots.images_of(meta)[side]) >= shots.MAX_IMAGES_PER_SIDE:
            raise HTTPException(status_code=409, detail=f"{team} already has {shots.MAX_IMAGES_PER_SIDE} screenshots for this game.")
        fname = shots.add_image(item_dir, meta, side, data, ext, info.get("name"))
        if side not in meta.get("rewarded", []):
            meta["rewarded"] = meta.get("rewarded", []) + [side]
            shots._write_meta(item_dir, meta)
            first_for_side = True
        out = shots._public(meta, "pending")

    reward, new_bal = 0.0, None
    if first_for_side:
        # Half the per-game reward per side: a game still pays the same in
        # total, however its two sides were split between members.
        reward, new_bal = _award_side_reward(info["name"])
    logger.info("[%s] POST boxscore/upload/side — %s in %s @ %s on %s (id=%s, %s, +NB¥%.2f)",
                info.get("name"), team, away_team, home_team, date, meta["id"], fname, reward)
    if out["ready"]:
        _notify_if_day_ready(date, season)
    return {"ok": True, "item": out, "nbyen_reward": reward, "nbyen_balance": new_bal}


def _award_side_reward(name: str) -> tuple[float, float]:
    return _award_amount(name, NBY_BOXSCORE_REWARD / 2, "Box score screenshot reward")


@router.delete("/api/boxscore/pending/{item_id}/images/{fname}")
def delete_pending_image(item_id: str, fname: str, info: dict = Depends(require_any_role("rosters", "stats"))):
    with shots.shots_lock:
        try:
            meta = shots.remove_image(item_id, fname)
        except KeyError:
            raise HTTPException(status_code=404, detail="Screenshot not found")
        out = shots._public(meta, "pending") if meta else None
    logger.info("[%s] DELETE boxscore/pending/%s/images/%s", info.get("name"), item_id, fname)
    return {"ok": True, "item": out}


@router.get("/api/boxscore/screenshots")
def list_screenshots(season: Optional[str] = Query(None), date: Optional[str] = Query(None)):
    """Every game with screenshots on file: pending (not yet parsed) and
    committed (kept 14 days). Public."""
    return shots.list_all(season=season, date=date)


@router.get("/api/boxscore/screenshots/{item_id}/{fname}")
def get_screenshot(item_id: str, fname: str):
    path = shots.image_path(item_id, fname)
    if not path:
        raise HTTPException(status_code=404, detail="Screenshot not found")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})


@router.post("/api/boxscore/queue")
def register_boxscore_queue(body: BoxscoreQueueRequest, info: dict = Depends(require_any_role("rosters", "stats"))):
    home_team = body.home_team.upper()
    away_team = body.away_team.upper()
    if home_team not in VALID_TEAMS or away_team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail="Invalid team abbreviation")
    game_type = _check_game_meta(body.date, body.season, body.game_type)

    if _game_in_data(body.date, home_team, away_team, body.season, game_type):
        raise HTTPException(status_code=409, detail=f"{home_team} vs {away_team} on {body.date} is already committed.")
    if _game_in_pending_screenshots(body.date, home_team, away_team):
        raise HTTPException(status_code=409, detail=f"A screenshot is already pending for {home_team} vs {away_team} on {body.date}.")
    if _game_in_manual_queue(body.date, home_team, away_team):
        raise HTTPException(status_code=409, detail=f"{home_team} vs {away_team} on {body.date} is already in the queue.")

    item_id = str(uuid.uuid4())[:8]
    with _manual_queue_lock:
        queue = json.loads(MANUAL_QUEUE_FILE.read_text()) if MANUAL_QUEUE_FILE.exists() else []
        queue.append({
            "id": item_id,
            "date": body.date,
            "home_team": home_team,
            "away_team": away_team,
            "season": body.season,
            "game_type": game_type,
            "queued_by": info.get("name"),
            "queued_at": datetime.now(timezone.utc).isoformat(),
        })
        _save_json(MANUAL_QUEUE_FILE, queue)

    reward, new_bal = _award_submission_reward(info["name"])
    logger.info("[%s] POST boxscore/queue — %s vs %s on %s (id=%s, +NB¥%.2f)", info.get("name"), home_team, away_team, body.date, item_id, reward)
    return {"ok": True, "id": item_id, "nbyen_reward": reward, "nbyen_balance": new_bal}


@router.get("/api/boxscore/queue")
def list_manual_queue(info: dict = Depends(require_any_role("rosters", "stats"))):
    with _manual_queue_lock:
        if not MANUAL_QUEUE_FILE.exists():
            return []
        return json.loads(MANUAL_QUEUE_FILE.read_text())


@router.delete("/api/boxscore/queue/{item_id}")
def delete_manual_queue_entry(item_id: str, info: dict = Depends(require_any_role("rosters", "stats"))):
    with _manual_queue_lock:
        if not MANUAL_QUEUE_FILE.exists():
            raise HTTPException(status_code=404, detail="Queue entry not found")
        queue = json.loads(MANUAL_QUEUE_FILE.read_text())
        new_queue = [q for q in queue if q["id"] != item_id]
        if len(new_queue) == len(queue):
            raise HTTPException(status_code=404, detail="Queue entry not found")
        _save_json(MANUAL_QUEUE_FILE, new_queue)
    logger.info("[%s] DELETE boxscore/queue/%s", info.get("name"), item_id)
    return {"ok": True}


@router.get("/api/boxscore/pending")
def list_pending_boxscores(info: dict = Depends(require_any_role("rosters", "stats"))):
    if not PENDING_BOXSCORES_DIR.exists():
        return []
    items = []
    for item_dir in PENDING_BOXSCORES_DIR.iterdir():
        meta_path = item_dir / "meta.json"
        if not meta_path.exists():
            continue
        meta = json.loads(meta_path.read_text())
        # `images` and `ready` normalized here so /parse-boxscores reads one
        # shape, whatever wrote the item.
        items.append({**meta, "images": shots.images_of(meta), "ready": shots.is_ready(meta)})
    items.sort(key=lambda x: x.get("uploaded_at") or x.get("id", ""))
    return items


@router.delete("/api/boxscore/pending/{item_id}")
def delete_pending_boxscore(item_id: str, info: dict = Depends(require_any_role("rosters", "stats"))):
    # Checked against the id pattern before it goes near a path: an id of ".."
    # would otherwise rmtree the whole data directory.
    if not shots._ID_RE.match(item_id):
        raise HTTPException(status_code=404, detail="Pending item not found")
    with shots.shots_lock:
        item_dir = PENDING_BOXSCORES_DIR / item_id
        if not item_dir.is_dir():
            raise HTTPException(status_code=404, detail="Pending item not found")
        shutil.rmtree(item_dir)
    logger.info("[%s] DELETE boxscore/pending/%s", info.get("name"), item_id)
    return {"ok": True}
