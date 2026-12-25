"""Errors members' browsers hit, sent by `theme-boot.js` on every page.

A page that breaks for a member used to tell nobody. `POST /api/clientlog` is
public, because signed-out pages break too, so what it can write is bounded on
every side:

- **One small file**, `~/.local/state/nbn/client-errors.json`, outside the data
  dir (it isn't league data and shouldn't be backed up). At most `MAX_GROUPS`
  errors with every field cut to length, so under 1 MB.
- **A repeat is a count, not a row.** The same error at the same place on the
  same page is one entry. One not seen for `KEEP_DAYS` is dropped.
- **Rate limited** per visitor and overall, per hour, counted in memory.
- **Nothing private is kept.** No name, IP or form contents; query strings and
  anything shaped like a token or an email are cut out before saving.

`GET` and `DELETE` are admin only.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .auth import require_admin
from .storage import _load_json

router = APIRouter()

LOG_FILE = Path.home() / ".local/state/nbn/client-errors.json"
KEEP_DAYS = 14
MAX_GROUPS = 300
MAX_BODY = 8_000
PER_VISITOR = 20   # an hour
OVERALL = 300      # an hour

_lock = threading.Lock()
_hour = 0
_hits: Counter = Counter()

# Not our bugs, or nothing in them to act on: a browser extension, a script from
# another site (the browser hides its details), a harmless layout notice, and a
# request cut off by leaving the page or losing signal.
_NOISE = re.compile(
    r"^Script error\.?$|ResizeObserver loop|AbortError|Failed to fetch|Load failed|"
    r"NetworkError when attempting|network connection was lost|(chrome|moz|safari-web)-extension://", re.I)

_SCRUB = [
    (re.compile(r"[?#][^\s:)\"']*"), ""),                           # query strings
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[email]"),
    (re.compile(r"\b(?=[\w-]*\d)[A-Za-z0-9_-]{24,}"), "[token]"),   # a token or session id
]


def _clean(value, limit: int) -> str:
    text = value if isinstance(value, str) else ""
    # Cut before scrubbing for speed, and with room so a token isn't cut in half
    # at the limit and left readable.
    text = text[:limit + 200]
    for pattern, sub in _SCRUB:
        text = pattern.sub(sub, text)
    return text[:limit].strip()


def _num(value) -> int | None:
    return value if isinstance(value, int) and 0 <= value < 10_000_000 else None


def _allowed(ip: str) -> bool:
    global _hour
    hour = int(time.time() // 3600)
    if hour != _hour:
        _hour = hour
        _hits.clear()
    if _hits[""] >= OVERALL or _hits[ip] >= PER_VISITOR:
        return False
    _hits[""] += 1
    _hits[ip] += 1
    return True


def _write(groups: dict) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LOG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(groups))
    tmp.chmod(0o600)
    tmp.replace(LOG_FILE)


@router.post("/api/clientlog", status_code=204)
async def report_error(request: Request) -> Response:
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
    with _lock:
        if not _allowed(ip):
            raise HTTPException(status_code=429, detail="Too many error reports")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise HTTPException(status_code=413, detail="Too large")
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Expected a JSON object")

    message = _clean(body.get("message"), 300)
    source, stack = _clean(body.get("source"), 200), _clean(body.get("stack"), 1500)
    page = _clean(body.get("page"), 200)
    line = _num(body.get("line"))
    if not message or _NOISE.search(message) or _NOISE.search(source) or _NOISE.search(stack):
        return Response(status_code=204)

    key = hashlib.sha256(json.dumps([message, source, line, page]).encode()).hexdigest()[:12]
    now = datetime.now(timezone.utc)
    with _lock:
        groups = _load_json(LOG_FILE, {})
        g = groups.setdefault(key, {"message": message, "source": source, "line": line,
                                    "col": _num(body.get("col")), "page": page,
                                    "count": 0, "first": now.isoformat()})
        g.update(count=g["count"] + 1, last=now.isoformat(), stack=stack,
                 browser=_clean(request.headers.get("user-agent"), 200))
        cutoff = (now - timedelta(days=KEEP_DAYS)).isoformat()
        kept = sorted(((k, v) for k, v in groups.items() if v["last"] >= cutoff),
                      key=lambda kv: kv[1]["last"], reverse=True)
        _write(dict(kept[:MAX_GROUPS]))
    return Response(status_code=204)


@router.get("/api/clientlog")
def list_errors(info: dict = Depends(require_admin)) -> list[dict]:
    """Newest first."""
    with _lock:
        groups = _load_json(LOG_FILE, {})
    return sorted(({"id": k, **v} for k, v in groups.items()), key=lambda g: g["last"], reverse=True)


@router.delete("/api/clientlog/{key}")
def clear_error(key: str, info: dict = Depends(require_admin)):
    """Drop one once it's fixed, so a return shows up as new."""
    with _lock:
        groups = _load_json(LOG_FILE, {})
        if groups.pop(key, None) is None:
            raise HTTPException(status_code=404, detail="No such error")
        _write(groups)
    return {"ok": True}
