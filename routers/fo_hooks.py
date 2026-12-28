"""One function per thing that happens, called from where it happens.

Each turns the event into a front office message and queues it (`fo_notify`).
`@_safe` makes every one of them a no-op off the live server, and swallows any
error: the trade, ballot or box score is already saved, and a notification must
never fail it.
"""
from __future__ import annotations

import functools
from datetime import date, timedelta
from typing import Optional

from . import fo_messages as m, fo_notify
from .constants import DATA_DIR, logger
from .league_time import league_today
from .storage import _load_json_shared

NEGOTIATION_GAP = 1800
FINAL_MAX_DAYS = 7


def _safe(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        if not fo_notify.active():
            return
        try:
            fn(*args, **kwargs)
        except Exception:
            logger.exception("fo_hooks.%s failed", fn.__name__)
    return run


def _name(slug: str) -> str:
    from .discord_notify import _player_name
    return _player_name(slug, _load_json_shared(DATA_DIR / "player-bios.json", {}))


# ── Trades ────────────────────────────────────────────────────────────────────

@_safe
def trade_changed(item: dict, countered_by: str = "", note: str = "") -> None:
    """New terms, from a counter or a linked extension: every team is asked again."""
    fo_notify.drop(f"trade:{item['id']}")
    _ask_consent(item, changed=True, countered_by=countered_by, note=note)


@_safe
def trade_proposed(item: dict, note: str = "") -> None:
    _ask_consent(item, note=note)


def _ask_consent(item: dict, changed: bool = False, countered_by: str = "", note: str = "") -> None:
    from . import trc_notify
    version = item.get("version") or 1
    legs = trc_notify._truncate(trc_notify._legs(item), 2500)
    for team in item["parties"]:
        fo_notify.emit(team, "trade_consent", m.trade_consent(
            team, item["parties"], legs, item["created_by"], item["id"], trc_notify.trade_path(item),
            extension=trc_notify.extension_line(item), changed=changed,
            countered_by=countered_by, version=version, note=trc_notify._truncate(note, 600)),
            ref=f"trade:{item['id']}")


@_safe
def trade_consented(item: dict, teams: list[str]) -> None:
    for team in teams:
        fo_notify.drop(f"trade:{item['id']}", team)


@_safe
def trade_update(item: dict, text: str) -> None:
    from . import trc_notify
    if item["status"] != "awaiting_consent":
        fo_notify.drop(f"trade:{item['id']}")
    for team in item["parties"]:
        fo_notify.emit(team, "trade_updates",
                       m.trade_update(trc_notify.trade_name(item), text, trc_notify.trade_path(item)))


# ── Options, holds, offer sheets, waivers ─────────────────────────────────────

@_safe
def team_options_due(team: str, left: str, closes: str, options: list[dict]) -> None:
    fo_notify.emit(team, "team_options", m.team_options_due(
        team, left, closes, sorted(f"{_name(o['slug'])} ({o['year']})" for o in options)))


@_safe
def team_option_declined(team: str, slug: str, year: str, status: str) -> None:
    fo_notify.emit(team, "team_options", m.team_option_declined(team, _name(slug), year, status))


@_safe
def fa_hold_renounced(team: str, slug: str) -> None:
    fo_notify.emit(team, "fa_holds", m.fa_hold_renounced(team, _name(slug)))


@_safe
def offer_sheet_received(details: dict) -> None:
    fo_notify.emit(details["retaining_team"], "offer_sheet",
                   m.offer_sheet_received(details["teams"][0], _name(details["player"])))


@_safe
def offer_sheet_decided(details: dict) -> None:
    fo_notify.emit(details["offering_team"], "offer_sheet_result", m.offer_sheet_result(
        details["retaining_team"], _name(details["player"]), details.get("outcome") == "matched"))


@_safe
def waiver_resolved(team: str, slug: str, claimed_by: Optional[str]) -> None:
    fo_notify.emit(team, "waiver_claims", m.waiver_claim(_name(slug), claimed_by == team, claimed_by))


@_safe
def released(team: str, slug: str) -> None:
    """A watched player hit the waiver wire."""
    for watcher in fo_notify.teams_wanting("watchlist"):
        if watcher != team and slug in fo_notify.watchlist(watcher):
            fo_notify.emit(watcher, "watchlist", m.watchlist([f"**{_name(slug)}** was waived by {team}"]))


# ── The PDC ───────────────────────────────────────────────────────────────────

@_safe
def fa_offer(offer: dict, text: str) -> None:
    fo_notify.emit(offer["team"], "fa_offers", m.fa_offer_update(_name(offer["player"]), text))


@_safe
def extension(proposal: dict, text: str) -> None:
    fo_notify.emit(proposal["team"], "extensions", m.extension_update(_name(proposal["player"]), text))


@_safe
def negotiation(team: str, title: str, author: str, link: str, ref: str) -> None:
    """Someone outside the team wrote. The message itself stays on the site."""
    from .auth import load_members
    if team.lower() in ((load_members().get(author) or {}).get("roles") or []):
        return
    fo_notify.emit(team, "negotiation", m.negotiation_message(title, author, link), ref=ref,
                   gap=NEGOTIATION_GAP, again=m.negotiation_more(title, link))


# ── Game day ──────────────────────────────────────────────────────────────────

@_safe
def entered_in_2k(team: str, what: str, by: Optional[str]) -> None:
    fo_notify.emit(team, "entered_2k", m.entered_in_2k(team, what, by or "a streamer"))


@_safe
def left_roster(removals: dict[str, set[str]]) -> None:
    """Players came off these teams' rosters: {team: {slug, ...}}. Checked on
    the notifier's thread once the transaction is done, so one that was undone
    says nothing."""
    removals = {team: set(slugs) for team, slugs in removals.items() if slugs}
    if removals:
        fo_notify.later(lambda: _rotation_gaps(removals))


def rotation_gone(settings: Optional[dict], roster: set) -> list[tuple[str, str, int]]:
    """(slug, slot, minutes) for each player the saved rotation uses who isn't on the roster."""
    out = []
    for slot, row in ((settings or {}).get("minutes") or {}).items():
        slug, minutes = row.get("slug"), int(row.get("minutes") or 0)
        if slug and slug not in roster and (minutes > 0 or slot in m.STARTING_SLOTS):
            out.append((slug, slot, minutes))
    return out


def _rotation_gaps(removals: dict[str, set[str]]) -> None:
    from . import inbox
    from .coaching_settings import _roster_slugs, load_coaching_settings
    from .constants import _txn_lock
    with _txn_lock:
        rosters = {team: set(_roster_slugs(team)) for team in removals}
    settings = load_coaching_settings()
    for team, left in removals.items():
        gone = rotation_gone(settings.get(team), rosters[team])
        if not left & {slug for slug, _, _ in gone}:
            continue
        rotation_saved(team)   # this one names everybody missing, so it replaces any before it
        named = [(_name(slug), slot, minutes) for slug, slot, minutes in gone]
        fo_notify.emit(team, "rotation_gap", m.rotation_gap(team, named), ref=f"rotation:{team}")
        names = ", ".join(name for name, _, _ in named)
        inbox.notify_role(team.lower(), f"{names} {'is' if len(named) == 1 else 'are'} still in {team}'s saved "
                          f"rotation but no longer on the roster. Set new minutes.",
                          link=f"/teams/{team}/#coaching", kind="games", ref=f"rotation:{team}")


@_safe
def rotation_saved(team: str) -> None:
    """A new rotation answers the notice, in the thread's queue and in the inbox."""
    from . import inbox
    ref = f"rotation:{team}"
    fo_notify.drop(ref, team)
    inbox.mark_read_where(lambda it: it.get("ref") == ref)


@_safe
def stream_live(games: list, stream_url: str) -> None:
    for away, home in games:
        for team in (away, home):
            fo_notify.emit(team, "game_live", m.game_live(team, away, home, stream_url))


@_safe
def scores_entered(day: str, season: str) -> None:
    """Each game on `day` once, for the teams that asked. The work happens on
    the notifier's thread, not on the box score upload."""
    if date.fromisoformat(day) < league_today() - timedelta(days=FINAL_MAX_DAYS):
        return
    if fo_notify.teams_wanting("final_score"):
        fo_notify.later(lambda: _final_scores(day, season))


def _final_scores(day: str, season: str) -> None:
    from . import results_post
    from .boxscores import get_boxscores
    from .fo_jobs import _once
    wanting = set(fo_notify.teams_wanting("final_score"))
    games = [g for g in get_boxscores(date=day, season=season) if {g["home_team"], g["away_team"]} & wanting]
    if not games:
        return
    records = results_post._records(season, day)
    for g in games:
        field = results_post._game_field(g, day, season, records)
        message = m.final_score(field["name"], field["value"], f"/boxscores/?date={day}")
        for team in {g["home_team"], g["away_team"]} & wanting:
            _once(f"final|{day}|{results_post._game_key(g)}|{team}",
                  lambda: fo_notify.emit(team, "final_score", message))


# ── Injuries and the trade block ──────────────────────────────────────────────

@_safe
def injuries(day: str, events: list[dict], names: dict) -> None:
    from .injuries import _ovr_bit
    lines: dict[str, list] = {}
    for e in events:
        who = f"**{names.get(e['slug']) or e['slug']}**"
        if e["kind"] == "healed":
            line = f"{who} is back from {e['before'].get('injury') or 'injury'}"
        else:
            a = e["after"]
            line = f"{who}, {(a.get('status') or 'hurt').lower()}: {a.get('injury')}, {a.get('duration')}{_ovr_bit(a)}"
        lines.setdefault(e.get("team"), []).append(line)
    for team, mine in lines.items():
        if team:
            fo_notify.emit(team, "injuries", m.injury_report(day, mine))


@_safe
def block_reminder(team: str, stale: list[tuple[str, str]], snooze_weeks: int) -> None:
    fo_notify.emit(team, "block_reminder", m.block_reminder(team, stale, snooze_weeks))
