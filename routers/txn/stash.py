"""Stashing an unsigned draft pick (§ 7.1, § 7.4)."""
from typing import Optional

from fastapi import HTTPException

from ..constants import ATTRIBUTES_FILE
from ..players import _build_team_map, _display_name, load_player_bios, save_player_bios
from ..storage import _load_json, _season_for_date, log_write
from .models import CheckResult, StashDetails


def _apply_stash(details: StashDetails, txn_date: str, info: dict,
                 txn_id: Optional[str] = None) -> str:
    """Records that a team is keeping a pick's unsigned draft rights past the
    § 7.1 signing deadline (a "stash"). Nothing about the player's status
    changes: they stay `draft-rights`, off the 15 and with no cap hold. What
    this adds is the record of *why*, so an unsigned pick the team chose to
    keep reads differently from one nobody got round to signing.

    The stash stands until the player is signed, renounced or voided (each of
    those drops it). It is not renewed yearly: a § 7.1 stash from an earlier
    league year is flagged for review on the team page instead. Returns the
    team."""
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")
    bio = bios[details.player]
    if bio.get("type") != "draft-rights":
        raise HTTPException(
            status_code=422,
            detail=f"Player {details.player!r} does not hold unsigned draft rights — only a drafted, unsigned pick can be stashed",
        )
    team = _build_team_map().get(details.player)
    if not team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")

    bio["stash"] = {
        "basis": details.basis,
        "season": _season_for_date(txn_date),
        "date": txn_date,
        "note": details.note.strip(),
        "txn_id": txn_id,
    }
    save_player_bios(bios)
    log_write(info, f"TXN stash — {details.player} ({team}, § {details.basis})")
    return team


def _in_current_2k(slug: str) -> bool:
    """Whether the 2K ratings scrape (player-attributes.json) has this player.
    Evidence, not proof: the scrape matches by name, so a stray match is
    possible, which is why the check built on it can be forced by the office."""
    return bool(_load_json(ATTRIBUTES_FILE, {}).get(slug))


def _validate_stash(details: StashDetails, ctx: dict) -> list[CheckResult]:
    """§ 7.1 / § 7.4: keeping a pick's unsigned rights past the deadline.

    Only the player's status and the 2K half of § 7.1 can be read from our
    data. Whether a player is sitting out, or is under an overseas contract,
    cannot, so those are stated as what the reviewer has to confirm rather
    than checked.
    """
    checks = []
    bio = ctx["bios"].get(details.player) or {}
    name = _display_name(bio.get("name") or "") or details.player
    team = _build_team_map().get(details.player)

    if bio.get("type") != "draft-rights":
        checks.append(CheckResult(
            check="stash_draft_rights", passed=False, level="error",
            message=(f"{name} does not hold unsigned draft rights (type: "
                     f"{bio.get('type') or 'unset'}) — only a drafted, unsigned pick "
                     f"can be stashed (§ 7.1)."),
        ))
    elif not team:
        checks.append(CheckResult(
            check="stash_draft_rights", passed=False, level="error",
            message=f"{name}'s draft rights are not on any roster (§ 7.1).",
        ))
    else:
        prior = bio.get("stash")
        extra = (f" Replaces the § {prior.get('basis')} stash recorded {prior.get('date')}."
                 if prior else "")
        checks.append(CheckResult(
            check="stash_draft_rights", passed=True, level="info",
            message=(f"{team} holds {name}'s unsigned draft rights. Stashing keeps "
                     f"them with no cap hold and off the roster count (§ 7.1).{extra}"),
        ))

    if not details.note.strip():
        what = ("the club and the contract he is on"
                if details.basis == "7.4" else "how he is sitting out this season")
        checks.append(CheckResult(
            check="stash_grounds", passed=False, level="error",
            message=f"Say why the rights qualify — {what} (§ {details.basis}).",
        ))

    if details.basis == "7.1":
        if _in_current_2k(details.player):
            checks.append(CheckResult(
                check="stash_not_in_2k", passed=False, level="error",
                message=(f"{name} has ratings in the 2K scrape. § 7.1 only lets a team "
                         f"keep unsigned rights to a player who is not in the current "
                         f"NBA 2K. If he's stashed overseas, use § 7.4 instead."),
            ))
        else:
            checks.append(CheckResult(
                check="stash_not_in_2k", passed=True, level="info",
                message=(f"{name} has no ratings in the 2K scrape (§ 7.1). That he is "
                         f"sitting out organized basketball is checked by hand."),
            ))
    else:
        checks.append(CheckResult(
            check="stash_grounds", passed=True, level="info",
            message=("The overseas contract is checked by hand (§ 7.4). If he signs "
                     "an NBA contract in real life, the team has 30 days to sign him "
                     "or let him go."),
        ))
    return checks
