"""Rerun the playoff odds and fair value soon after a roster changes.

The hourly timer (`nbn-playoff-odds.timer`) prices whatever is on disk, so a
trade, signing or injury report already reaches the /finances Market tab
within the hour. This brings it down to about a minute: `schedule()` is called
after each such write, and the run follows `DELAY` seconds later.

One pending run covers every write before it, because the script reads the
files when it starts, not when it was asked for. So a burst of moves (deadline
day, a session in team edit mode) costs one run, not one per move. A write
that lands while a run is going asks for one more after it.

Off until `enable()`, which only `main.py`'s lifespan calls. Tests and the
timer jobs import the routers that call `schedule()` without ever starting
the server, and must not start a real run against the live data dir.
"""
import subprocess
import sys
import threading
from pathlib import Path

ODDS_SCRIPT = Path(__file__).resolve().parent.parent / "snapshot_playoff_odds.py"
DELAY = 60

_enabled = False
_lock = threading.Lock()
_pending = False   # a timer is set and hasn't started its run
_running = False
_again = False     # a write landed during the run


def enable() -> None:
    global _enabled
    _enabled = True


def run_now() -> None:
    """Run the odds script and wait for it. It takes its own lock, so this
    and the timer never write at once."""
    try:
        subprocess.run([sys.executable, str(ODDS_SCRIPT)], cwd=str(ODDS_SCRIPT.parent),
                       capture_output=True, text=True, timeout=600)
    except Exception as e:
        print(f"playoff odds refresh failed: {e}", file=sys.stderr)


def schedule() -> None:
    global _pending, _again
    if not _enabled:
        return
    with _lock:
        if _pending:
            return
        if _running:
            _again = True
            return
        _pending = True
    t = threading.Timer(DELAY, _fire)
    t.daemon = True
    t.start()


def _fire() -> None:
    global _pending, _running, _again
    with _lock:
        _pending = False
        _running = True
    try:
        run_now()
    finally:
        with _lock:
            _running = False
            again, _again = _again, False
        if again:
            schedule()
