"""A team's edits to an offer or extension proposal the committee sent back.

A sent-back bid stays live: it is still on the ballot and can still win. Its
team may edit it, and until 2026-12-24 those edits were written straight onto
the bid, so terms nobody had voted on, been told about or checked against the
rules could be the ones signed. They are kept in `revision` instead, and
replace the real terms only when the team resubmits.

`terms` is the tuple of top-level keys that make up the bid's terms.
"""
from __future__ import annotations

import copy


def editable(rec: dict, terms: tuple[str, ...]) -> dict:
    """The dict an edit writes to: a draft itself, or a sent-back bid's
    revision, which starts as a copy of the current terms."""
    if rec["status"] != "returned":
        return rec
    if not rec.get("revision"):
        rec["revision"] = {k: copy.deepcopy(rec.get(k)) for k in terms}
    return rec["revision"]


def apply(rec: dict) -> None:
    """On resubmit, the revision becomes the terms."""
    rec.update(rec.pop("revision", None) or {})


def view(rec: dict, own: bool) -> dict:
    """The record as a reader may see it. Only the bidding team reads its
    unsent revision; everyone else is told that there is one."""
    out = {k: v for k, v in rec.items() if own or k != "revision"}
    out["revision_pending"] = rec.get("status") == "returned" and bool(rec.get("revision"))
    return out
