"""Power-rankings article type — ballots, consensus, blurbs.

A power-rankings article is an ordinary news article (same store, same
draft → submitted → published lifecycle) carrying an extra block of fields. It
adds one thing the plain type doesn't have: a *ballot phase* between draft and
publish, in which invited members each rank all 30 teams and write blurbs.

Pure logic only — no FastAPI, no file I/O, no lock. `news.py` owns the routes,
the article store and the single `_news_lock`; every function here takes an
article dict (and sometimes the whole list) and returns data or mutates that
dict in place. Importing nothing from `news.py` is what lets `news.py` import
this without a cycle, and is why the consensus math is directly testable.

The four rules the league settled on, which the code below is shaped around:

  * **Pure average, no override.** The published order is the mean rank across
    submitted ballots, full stop — the author cannot move a team. `final` is
    computed at publish and frozen (see `freeze`), so a ballot edited or a
    voter added afterwards can never silently restate a published ranking.
  * **Blind until close.** While `phase == "voting"` nobody — the author
    included — may read anyone else's ballot. `redact` enforces that; the
    author is usually a voter too, and a live peek would anchor them exactly
    the way seeing other ballots would anchor anyone else. A *draft* is held
    server-side (see `save_draft`) and is blind on the same terms: the author
    learns that someone has started, never what they have ranked.
  * **Any voter claims a team.** Blurbs are first-come: a voter claims a team,
    writes it, and is credited on the published page. The author may edit any
    blurb and reassign a claim. There is no approval step — one existed until
    2026-08-30 and gated nothing: publishing never checked it and the published
    page never read it, so it was a checklist pretending to be a workflow.
    Open from the `voting` phase, so a voter can write
    while the ballot is still out rather than queueing behind the close;
    unlike ballots, blurbs are **not** blind (decided by the league
    2026-08-30), so a blurb written mid-vote is readable by voters who have not
    ranked yet.
  * **Recurring, with movement.** Editions are chained by `series_id` +
    `prev_id`, so every team carries ▲/▼ against the previous edition.
"""

from datetime import datetime, timezone
from typing import Optional

from .constants import VALID_TEAMS

PR_TYPE = "power_rankings"

# Phases, in order. `setup` and `voting` sit inside news status "draft";
# publishing happens from `blurbs` or `final` via the ordinary publish route.
PHASES = ("setup", "voting", "blurbs", "final")

# Only forward moves, except reopening voting from `blurbs` — which the author
# needs when a straggler turns up after close. Reopening deliberately does NOT
# clear existing ballots: they were submitted blind and stay valid.
PHASE_NEXT = {
    "setup": {"voting"},
    "voting": {"blurbs"},
    "blurbs": {"voting", "final"},
    "final": {"blurbs"},
}

MAX_BLURB_LEN = 2500
MAX_BASELINE_LABEL = 80
MAX_VOTERS = 40


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_ranking(a: dict) -> bool:
    return (a or {}).get("type") == PR_TYPE


def scaffold(series_id: Optional[str], prev_id: Optional[str]) -> dict:
    """The extra fields a power-rankings article carries, merged in at create."""
    return {
        "type": PR_TYPE,
        "series_id": (series_id or "main").strip() or "main",
        "prev_id": (prev_id or None),
        "edition": None,        # assigned at publish, by position in the series
        "phase": "setup",
        "voters": [],           # member names invited to rank
        "ballots": {},          # name -> {"order": [30 abbrs], "submitted_at": iso}
        "blurbs": {},           # ABBR -> {"claimed_by", "body", "updated_at"}
        "baseline": None,       # {"label", "ranks": {ABBR: rank}} — movement when there is no prev_id
        "final": None,          # frozen consensus rows, set once at publish
    }


# ── Voters and ballots ────────────────────────────────────────────────────────

def is_voter(a: dict, name: Optional[str]) -> bool:
    return bool(name) and name in (a.get("voters") or [])


def set_voters(a: dict, names: list[str], known_members: set[str]) -> list[str]:
    """Replace the invite list. Unknown names are rejected rather than silently
    dropped — a typo'd invite is a voter who never shows up and a ranking that
    waits forever for them."""
    clean, seen = [], set()
    for n in names or []:
        n = str(n).strip()
        if not n or n in seen:
            continue
        if n not in known_members:
            raise ValueError(f"unknown member: {n}")
        seen.add(n)
        clean.append(n)
        if len(clean) > MAX_VOTERS:
            raise ValueError(f"at most {MAX_VOTERS} voters")
    # Dropping a voter drops their ballot too; leaving it behind would keep
    # counting someone who is no longer in the ranking.
    a["voters"] = clean
    a["ballots"] = {k: v for k, v in (a.get("ballots") or {}).items() if k in seen}
    return clean


def validate_order(order) -> list[str]:
    """A ballot is a permutation of all 30 teams — no partial ballots, since a
    missing team has no defensible average."""
    if not isinstance(order, list):
        raise ValueError("order must be a list of team abbreviations")
    up = [str(t).strip().upper() for t in order]
    if len(up) != len(VALID_TEAMS) or set(up) != set(VALID_TEAMS):
        missing = sorted(VALID_TEAMS - set(up))
        dupes = sorted({t for t in up if up.count(t) > 1})
        detail = []
        if missing:
            detail.append("missing " + ", ".join(missing[:5]) + ("…" if len(missing) > 5 else ""))
        if dupes:
            detail.append("duplicated " + ", ".join(dupes[:5]))
        raise ValueError("ballot must rank all 30 teams exactly once"
                         + (" (" + "; ".join(detail) + ")" if detail else ""))
    return up


def _open_ballot(a: dict, name: str):
    if a.get("phase") != "voting":
        raise ValueError("voting is not open on this ranking")
    if not is_voter(a, name):
        raise ValueError("you are not on this ranking's voter list")
    return (a.get("ballots") or {}).get(name) or {}


def set_ballot(a: dict, name: str, order) -> dict:
    _open_ballot(a, name)
    now = _now()
    ballot = {"order": validate_order(order), "submitted_at": now, "saved_at": now}
    a.setdefault("ballots", {})[name] = ballot
    return ballot


def save_draft(a: dict, name: str, order) -> dict:
    """Store a working order without counting it.

    A draft is the same shape as a submitted ballot — a full 30-team order,
    because a voter reorders a seeded list rather than building one from
    nothing — and differs only in a null `submitted_at`, which is precisely
    what `submitted_ballots` filters on. So a draft reaches the server, follows
    someone from their phone to their desk, and still never reaches the
    average.

    A ballot that has already been submitted stays submitted: this updates the
    order in place and leaves `submitted_at` alone. The page has always told a
    voter they may keep changing a ballot until voting closes, so autosaving
    those changes keeps that promise rather than making a new one — and the
    alternative, silently un-submitting someone because they nudged one row,
    would drop them out of the count without telling them.
    """
    prev = _open_ballot(a, name)
    ballot = {"order": validate_order(order),
              "submitted_at": prev.get("submitted_at"),
              "saved_at": _now()}
    a.setdefault("ballots", {})[name] = ballot
    return ballot


def started_ballots(a: dict) -> dict:
    """Saved but not submitted — someone is part-way through."""
    return {n: b for n, b in (a.get("ballots") or {}).items()
            if b.get("order") and not b.get("submitted_at")}


def submitted_ballots(a: dict) -> dict:
    return {n: b for n, b in (a.get("ballots") or {}).items()
            if b.get("submitted_at") and b.get("order")}


# ── Consensus ─────────────────────────────────────────────────────────────────

def consensus(a: dict) -> list[dict]:
    """Mean rank across submitted ballots, ascending — the published order.

    Teams that draw level **share a rank** and the next rank skips past them
    (…12, T-13, T-13, 15…), which is what the league's own sheets have always
    done. The tie is judged on `avg` as rendered — the figure rounded to two
    places — so two rows can never show the same average next to different
    ranks. Within a tie the order is alphabetical, and nothing about it is the
    author's to change; first-place votes are reported but no longer break a
    tie, because a visible "T-13" that a hidden count had already decided would
    be a lie about what happened.
    """
    ballots = submitted_ballots(a)
    if not ballots:
        return []
    rows = []
    for team in sorted(VALID_TEAMS):
        ranks = [b["order"].index(team) + 1 for b in ballots.values()]
        rows.append({
            "team": team,
            "avg": round(sum(ranks) / len(ranks), 2),
            "firsts": sum(1 for r in ranks if r == 1),
            "hi": min(ranks),
            "lo": max(ranks),
            "votes": len(ranks),
        })
    rows.sort(key=lambda r: (r["avg"], r["team"]))
    rank = 1
    for i, r in enumerate(rows, 1):
        if i > 1 and r["avg"] != rows[i - 2]["avg"]:
            rank = i
        r["rank"] = rank
    counts: dict[int, int] = {}
    for r in rows:
        counts[r["rank"]] = counts.get(r["rank"], 0) + 1
    for r in rows:
        r["tied"] = counts[r["rank"]] > 1
    return rows


def baseline_ranks(a: dict) -> dict[str, int]:
    """The `{team: rank}` map of an edition's baseline, or `{}` if it has none."""
    return {t: int(n) for t, n in (((a or {}).get("baseline") or {}).get("ranks") or {}).items()}


def apply_movement(rows: list[dict], prev_final: Optional[list[dict]],
                   baseline: Optional[dict] = None) -> list[dict]:
    """Stamp each row with its rank in the previous edition and the delta.

    `move` is positive for a climb (rank 5 → 2 is +3). A team with no previous
    rank gets `prev: None, move: None`, which the page renders as "new" rather
    than as a zero move.

    Where an edition comes first in its series and so has no `prev_id` to
    measure against, a `baseline` — a ranking that exists outside the site, a
    league sheet from before this was built — stands in for the previous
    edition. It is only ever a fallback: an edition chained to a real one
    measures against that, so a baseline left on an article can never quietly
    override the edition before it.
    """
    prev_rank = {r["team"]: r["rank"] for r in (prev_final or [])}
    if not prev_rank:
        prev_rank = {t: int(n) for t, n in ((baseline or {}).get("ranks") or {}).items()}
    for r in rows:
        p = prev_rank.get(r["team"])
        r["prev"] = p
        r["move"] = (p - r["rank"]) if p else None
    return rows


def set_baseline(a: dict, ranks: Optional[dict], label: Optional[str]) -> Optional[dict]:
    """Set (or with empty `ranks`, clear) the ranking this edition moves from.

    Every team must be named, because a half-filled baseline would render as a
    table where some rows moved and others are inexplicably "new". Ranks may
    repeat — the source may have had its own ties — and need not be dense.
    """
    if not ranks:
        a["baseline"] = None
        return None
    label = (label or "").strip()
    if not label:
        raise ValueError("a baseline needs a label — it is what the page calls it")
    if len(label) > MAX_BASELINE_LABEL:
        raise ValueError(f"label must be {MAX_BASELINE_LABEL} characters or fewer")
    clean: dict[str, int] = {}
    for team, rank in ranks.items():
        team = str(team).strip().upper()
        if team not in VALID_TEAMS:
            raise ValueError(f"unknown team: {team}")
        try:
            rank = int(rank)
        except (TypeError, ValueError):
            raise ValueError(f"{team}: rank must be a number")
        if rank < 1:
            raise ValueError(f"{team}: rank must be 1 or more")
        clean[team] = rank
    missing = sorted(set(VALID_TEAMS) - set(clean))
    if missing:
        raise ValueError(f"baseline is missing {len(missing)} teams: {', '.join(missing)}")
    a["baseline"] = {"label": label, "ranks": clean}
    return a["baseline"]


# ── Blurbs ────────────────────────────────────────────────────────────────────

# Claiming and writing open at `voting`, not at the close of it. Waiting for the
# whole vote to land before anyone could start meant the blurbs were the long
# pole on every edition. `final` is writable too (set_blurb below) so a typo in
# a finished edition is still fixable; claiming is not, since by then every team
# is spoken for.
BLURB_PHASES = ("voting", "blurbs")


def _blurb(a: dict, team: str) -> dict:
    return a.setdefault("blurbs", {}).setdefault(
        team, {"claimed_by": None, "body": "", "updated_at": None})


def claim_blurb(a: dict, team: str, name: str, is_editor: bool) -> dict:
    team = str(team).strip().upper()
    if team not in VALID_TEAMS:
        raise ValueError(f"unknown team: {team}")
    if a.get("phase") not in BLURB_PHASES:
        raise ValueError("blurbs are not open on this ranking")
    if not is_editor and not is_voter(a, name):
        raise ValueError("only invited voters can claim a blurb")
    b = _blurb(a, team)
    if b["claimed_by"] and b["claimed_by"] != name and not is_editor:
        raise ValueError(f"{team} is already claimed by {b['claimed_by']}")
    b["claimed_by"] = name
    b["updated_at"] = _now()
    return b


def release_blurb(a: dict, team: str, name: str, is_editor: bool) -> dict:
    team = str(team).strip().upper()
    b = _blurb(a, team)
    if b["claimed_by"] != name and not is_editor:
        raise ValueError("only the claimer or an editor can release this blurb")
    b["claimed_by"] = None
    b["updated_at"] = _now()
    return b


def set_blurb(a: dict, team: str, name: str, body: Optional[str],
              is_editor: bool) -> dict:
    """Write a blurb.

    An editor writing an unclaimed team's blurb claims it for themselves — the
    author covering a team nobody took should still be credited for it.
    """
    team = str(team).strip().upper()
    if team not in VALID_TEAMS:
        raise ValueError(f"unknown team: {team}")
    b = _blurb(a, team)
    if body is not None:
        if b["claimed_by"] != name and not is_editor:
            raise ValueError(f"{team} is claimed by {b['claimed_by'] or 'nobody'}")
        if a.get("phase") not in BLURB_PHASES + ("final",):
            raise ValueError("blurbs are not open on this ranking")
        text = str(body).strip()
        if len(text) > MAX_BLURB_LEN:
            raise ValueError(f"blurb is limited to {MAX_BLURB_LEN} characters")
        b["body"] = text
        if is_editor and not b["claimed_by"]:
            b["claimed_by"] = name
        b["updated_at"] = _now()
    return b


def blurb_progress(a: dict) -> dict:
    blurbs = a.get("blurbs") or {}
    written = [t for t in VALID_TEAMS if (blurbs.get(t, {}).get("body") or "").strip()]
    return {
        "written": len(written),
        "total": len(VALID_TEAMS),
        "unwritten": sorted(set(VALID_TEAMS) - set(written)),
    }


# ── Phase and publish ─────────────────────────────────────────────────────────

def set_phase(a: dict, phase: str) -> str:
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {', '.join(PHASES)}")
    cur = a.get("phase") or "setup"
    if phase == cur:
        return cur
    if phase not in PHASE_NEXT.get(cur, set()):
        raise ValueError(f"cannot move from {cur} to {phase}")
    if phase == "voting" and not (a.get("voters") or []):
        raise ValueError("invite at least one voter before opening the ballot")
    if phase == "blurbs" and cur == "voting" and not submitted_ballots(a):
        raise ValueError("no ballots have been submitted yet")
    a["phase"] = phase
    return phase


def series_editions(articles: list[dict], series_id: str) -> list[dict]:
    """Published editions of one series, oldest first."""
    out = [a for a in articles
           if is_ranking(a) and a.get("series_id") == series_id
           and a.get("status") == "published"]
    out.sort(key=lambda a: (a.get("edition") or 0, a.get("published_at") or ""))
    return out


def freeze(a: dict, articles: list[dict]) -> list[dict]:
    """Compute the consensus once, stamp movement, and store it as `final`.

    Called from the publish route. After this the published order is a stored
    fact rather than a live recomputation, so a late ballot edit cannot rewrite
    an edition that has already gone out.

    Publishing straight out of the `voting` phase is refused. It would freeze a
    half-collected ranking and — because publishing makes the article public,
    ballots and all — reveal ballots that were cast on the promise of being
    blind until the author closed the vote. Closing voting is what turns that
    promise off, so it has to happen first.
    """
    if a.get("phase") in ("setup", "voting"):
        raise ValueError("close voting before publishing — ballots are still blind")
    rows = consensus(a)
    if not rows:
        raise ValueError("cannot publish a ranking with no submitted ballots")
    prev = next((p for p in articles if p.get("id") == a.get("prev_id")), None)
    apply_movement(rows, (prev or {}).get("final"), a.get("baseline"))
    a["final"] = rows
    a["phase"] = "final"
    if not a.get("edition"):
        a["edition"] = len(series_editions(articles, a.get("series_id") or "main")) + 1
    return rows


# ── Revising a ballot after publish ──────────────────────────────────────────
#
# Publishing freezes the order (see `freeze`), and that stays the rule. The one
# way round it is a grant: the author or an editor unlocks one voter's ballot on
# a published edition, that voter resubmits once, and the stored table is
# recomputed in place. Asked for 2026-11-30, when a voter wanted to change a
# ballot the morning after an edition went out. It is a grant and not an open
# door so that a published ranking cannot drift on its own after people have
# read it; the Discord post is not re-sent, and nobody but the voter is told.

def later_edition(a: dict, articles: list[dict]) -> Optional[dict]:
    """A published edition that measures its movement against this one."""
    return next((x for x in articles
                 if x.get("prev_id") == a.get("id") and x.get("status") == "published"),
                None)


def grant_revision(a: dict, name: str, by: str, articles: list[dict]) -> dict:
    if a.get("status") != "published" or not a.get("final"):
        raise ValueError("only a published edition can be revised — before that, reopen voting")
    if not is_voter(a, name):
        raise ValueError(f"{name} is not on this ranking's voter list")
    if later_edition(a, articles):
        # The next edition's arrows were stamped against this table, so moving
        # it now would quietly make them wrong.
        raise ValueError("a later edition already measures its movement from this one")
    grant = {"by": by, "at": _now()}
    a.setdefault("revisions", {})[name] = grant
    return grant


def revoke_revision(a: dict, name: str) -> None:
    if name not in (a.get("revisions") or {}):
        raise ValueError(f"{name} has no open revision on this edition")
    del a["revisions"][name]


def revise_ballot(a: dict, name: str, order, articles: list[dict]) -> list[dict]:
    """Replace a granted voter's ballot and restate the published table.

    The rows keep the roster and season line publish stamped on them: the
    revision changes the voting, not what the teams looked like that night.
    The grant is spent by the submit, and the change is logged on the article.
    """
    grant = (a.get("revisions") or {}).get(name)
    if a.get("status") != "published" or not grant:
        raise ValueError("your ballot on this edition is not open for revision")
    if later_edition(a, articles):
        raise ValueError("a later edition already measures its movement from this one")
    clean = validate_order(order)
    old = (a.get("ballots") or {}).get(name) or {}
    now = _now()
    a.setdefault("ballots", {})[name] = {
        "order": clean, "submitted_at": old.get("submitted_at") or now, "saved_at": now,
        "revised_at": now,
    }
    snap = {r["team"]: r for r in (a.get("final") or [])}
    rows = consensus(a)
    prev = next((p for p in articles if p.get("id") == a.get("prev_id")), None)
    apply_movement(rows, (prev or {}).get("final"), a.get("baseline"))
    for r in rows:
        for k in ("roster", "season_line"):
            if k in snap.get(r["team"], {}):
                r[k] = snap[r["team"]][k]
    a["final"] = rows
    del a["revisions"][name]
    a.setdefault("revision_log", []).append(
        {"voter": name, "granted_by": grant.get("by"), "at": now})
    return rows


# ── Read-side redaction ───────────────────────────────────────────────────────

def redact(a: dict, viewer: Optional[str], is_editor: bool,
           prev_final: Optional[list[dict]] = None) -> dict:
    """Viewer-safe copy of a ranking article.

    While voting is open every ballot but the viewer's own is reduced to "has
    submitted, at this time" — for the author too (see the module docstring).
    Once voting closes the ballots open up to everyone, including the public
    after publish: blind voting is about anchoring, not secrecy.

    The **author is the exception, at every phase** (decided by the league
    2026-08-24): they see the edition exactly as it would publish — the
    running order, every ballot, the lot. They run the vote and can close it
    at will, so withholding any of it from them was never really withholding
    it, and a preview that hides half the page is not a preview of anything.
    Blind still means blind *between voters*, which is the anchoring the phase
    exists to prevent, and the ballot page says who can see what.
    """
    out = dict(a)
    if not is_ranking(a):
        return out

    # Editors are never blind: the author's preview is the published page or
    # it is not a preview. Everyone else is blind while the vote is open.
    blind = a.get("phase") == "voting" and not is_editor
    ballots = a.get("ballots") or {}
    if blind:
        out["ballots"] = {
            n: ({"order": b.get("order"), "submitted_at": b.get("submitted_at"),
                 "saved_at": b.get("saved_at")}
                if n == viewer else {"submitted_at": b.get("submitted_at")})
            for n, b in ballots.items()
        }
        # No consensus for a voter mid-vote — it is the anchor the whole
        # phase exists to prevent, and it leaks the ballots it is made of.
        out["consensus"] = None
    else:
        out["ballots"] = ballots
        # A published edition shows its frozen `final`; an in-progress one shows
        # the live standing, with movement against the previous edition so the
        # author can see the shape of the piece before publishing it.
        out["consensus"] = a.get("final") or apply_movement(
            consensus(a), prev_final, a.get("baseline"))

    # Where a fresh ballot starts. The previous edition's finish is the least
    # arbitrary starting point there is, and it saves a voter 30 drags to
    # express "much the same as last week". A baseline stands in for it on a
    # first edition; the page falls back to last season's record when there is
    # neither.
    seed = [r["team"] for r in (prev_final or [])]
    if not seed:
        base = baseline_ranks(a)
        seed = sorted(base, key=lambda t: (base[t], t))
    out["seed_order"] = seed or None

    voters = set(a.get("voters") or [])
    done = set(submitted_ballots(a))
    # True while the order on show is still being collected. Nothing renders a
    # banner off it — a preview is meant to read exactly like the published
    # page — but it is the honest answer to "is this the result yet?" for
    # anything that needs to ask.
    out["provisional"] = bool(out.get("consensus")) and not a.get("final")

    out["ballot_progress"] = {
        "submitted": sorted(done),
        # Part-way through, and visible to the author as such. It says nothing
        # about *what* they have ranked — blind is blind — only that they have
        # started, which is the difference between chasing someone and leaving
        # them alone.
        "started": sorted(set(started_ballots(a)) & voters),
        "pending": sorted(voters - done),
        "voters": len(voters),
    }
    out["blurb_progress"] = blurb_progress(a)
    out["viewer_is_voter"] = is_voter(a, viewer)
    out["viewer_can_revise"] = bool(viewer) and viewer in (a.get("revisions") or {})
    # Who holds an open grant is the author's business; the voter only needs
    # to know about their own, which `viewer_can_revise` says.
    if not is_editor:
        out.pop("revisions", None)
    return out
