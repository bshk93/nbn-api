#!/usr/bin/env python3
"""Refresh the IRL feed's game logs. Run by `nbn-irl.timer`.

    venv/bin/python fetch_irl.py              # every sport in routers/irl.py SPORTS
    venv/bin/python fetch_irl.py --sport nba  # one sport
    venv/bin/python fetch_irl.py --force      # refetch closed seasons too

A thin wrapper so the timer does not have to know the module layout. The work
is in routers/irl.py. Writes only under the data dir's `irl/`, which is a cache
of ESPN's data and safe to delete and refetch.

A sport is down when its run raises or every refetch in it fails. After
DOWN_AFTER runs in a row it posts once to ``DISCORD_ALERT_CHANNEL`` (inert if
unset), and once more when it is back. One bad player is not an outage.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from routers import discord_transport as transport
from routers import irl

DISCORD_ALERT_CHANNEL = os.environ.get("DISCORD_ALERT_CHANNEL", "").strip()
DOWN_AFTER = 3
STATE = Path.home() / ".local/state/nbn/irl-fetch.json"


def post(text: str) -> bool:
    if not transport.configured(DISCORD_ALERT_CHANNEL):
        return False
    return transport.send_now(DISCORD_ALERT_CHANNEL, {"content": f"**IRL feed**\n{text}"[:1990]},
                              max_burst=4, burst_window=3600)


def track(state: dict, sport: str, problem) -> None:
    """Count a sport's failed runs in `state` and post when it goes down or
    comes back. `alerted` is set only once the post is delivered, so a failed
    post is tried again on the next run."""
    label = irl.SPORTS[sport]["label"]
    st = state.get(sport) or {}
    if problem:
        st.setdefault("since", datetime.now(timezone.utc).isoformat(timespec="minutes"))
        st["streak"] = st.get("streak", 0) + 1
        if st["streak"] >= DOWN_AFTER and not st.get("alerted"):
            st["alerted"] = post(f"{label} game logs have failed {st['streak']} runs in a row "
                                 f"(since {st['since'][:16]} UTC): {problem}. The IRL tab is not updating.")
        state[sport] = st
    else:
        if st.get("alerted") and not post(f"{label} game logs are updating again (down since {st['since'][:16]} UTC)."):
            return
        state.pop(sport, None)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sport", action="append", choices=sorted(irl.SPORTS),
                    help="limit to this sport (repeatable)")
    ap.add_argument("--force", action="store_true",
                    help="refetch seasons that are already closed")
    args = ap.parse_args()
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    summary, failed = {}, False
    # One sport at a time, so one being down can't stop the other.
    for sport in args.sport or irl.SPORTS:
        problem = None
        try:
            done = irl.fetch_all(sports=[sport], force=args.force)
            summary.update(done)
            s = done.get(sport) or {}
            if s.get("failed"):
                failed = True
                if not s["ok"]:
                    problem = f"all {len(s['failed'])} player fetches failed"
        except Exception as e:  # noqa: BLE001 — reported, and the exit code says so
            irl.logger.exception("irl: %s run failed", sport)
            problem, failed = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}", True
        track(state, sport, problem)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2))
    print(json.dumps(summary))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
