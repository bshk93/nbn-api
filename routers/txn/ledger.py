"""The transaction ledger: load, append, and what is sealed from the public list."""
import secrets
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException

from .. import odds_refresh
from ..constants import TRANSACTIONS_FILE, _txn_lock
from ..storage import _load_json, _save_json
from .models import TransactionIn


# § 5.1 waiver claims are sealed (nbn-today/docs/waiver-wire-spec.md § 2) — a
# pending `waiver_claim` (and its `waiver_claim_withdraw`) must never surface
# through the general-purpose, unauthenticated ledger endpoints below.
# routers/waivers.py reads the raw ledger directly via `_load_transactions`,
# bypassing this redaction entirely, which is exactly where these belong.
_SEALED_TXN_TYPES = {"waiver_claim", "waiver_claim_withdraw"}


def _load_transactions() -> list[dict]:
    return _load_json(TRANSACTIONS_FILE, [])


def _refuse_unlock_over_txn(txn_id: Optional[str]):
    """A committee unlock (FA's after declare-winner, PO-EXT's after an
    agreed finalize) reopens a vote whose result was already written. While
    that transaction is on the ledger, reopening would leave the contract on
    the books with no vote behind it, and a second finalize would write it
    again. So unlock waits until the office has undone it."""
    if txn_id and any(t.get("id") == txn_id for t in _load_transactions()):
        raise HTTPException(409, f"This result was written to the ledger as transaction {txn_id}. "
                                 f"Take the contract off the player's bio and delete that entry "
                                 f"on /transactions first, then unlock.")


def _append_transaction(txn: dict):
    txns = _load_transactions()
    txns.append(txn)
    _save_json(TRANSACTIONS_FILE, txns)
    odds_refresh.schedule()


def _append_historical(txn_type: str, stored_details: dict, body: TransactionIn, info: dict) -> dict:
    """Shared by the _create_historical_* helpers below: log a transaction for
    display on player/team pages without touching current roster, cap, or
    team-state data. For backfilling transactions that predate this log, or
    whose effects current data already reflects — replaying them through the
    normal _apply_* path would re-apply moves that have already happened.
    """
    stored_details["historical"] = True
    txn = {
        "id": secrets.token_hex(8),
        "type": txn_type,
        "date": body.date,
        "created_by": info.get("name", "unknown"),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": body.description,
        "details": stored_details,
    }
    with _txn_lock:
        _append_transaction(txn)
    return txn
