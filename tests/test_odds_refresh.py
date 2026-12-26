"""A roster write reruns the odds and fair value soon, once per burst.

What is pinned here:

  * **Off until the server enables it,** so a test or timer job that writes
    the ledger never starts a real run against the live data dir.
  * **A burst costs one run.** Writes while a run is pending add nothing; the
    run reads the files when it starts, so it covers them.
  * **A write during a run gets one more run after it,** since that run may
    have read the files before the write.
  * **Every roster write path asks for one:** the ledger append every
    transaction goes through, a team's roster PUT, an injury report commit.

    venv/bin/python -m tests.test_odds_refresh
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import odds_refresh as orf  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra else ''}")
    if not cond:
        FAILS.append(name)


def reset():
    orf._enabled = False
    orf._pending = orf._running = orf._again = False


def main():
    runs = []
    timers = []

    class FakeTimer:
        def __init__(self, delay, fn):
            self.delay, self.fn = delay, fn
            self.daemon = False

        def start(self):
            timers.append(self)

    real_timer, real_run = threading.Timer, orf.run_now
    orf.threading.Timer = FakeTimer
    orf.run_now = lambda: runs.append(1)
    try:
        print("off until enabled")
        reset()
        orf.schedule()
        check("no timer before enable()", timers == [], timers)

        print("a burst is one run")
        reset()
        orf.enable()
        orf.schedule()
        orf.schedule()
        orf.schedule()
        check("one timer for three writes", len(timers) == 1, timers)
        check("the timer waits DELAY seconds", timers[0].delay == orf.DELAY, timers[0].delay)
        check("and is a daemon, so it never holds the server open", timers[0].daemon)
        timers.pop().fn()
        check("it runs once", runs == [1], runs)
        orf.schedule()
        check("a write after the run sets a new timer", len(timers) == 1, timers)
        timers.clear()
        runs.clear()

        print("a write during a run")
        reset()
        orf.enable()

        def run_with_write():
            runs.append(1)
            orf.schedule()   # lands while this run is going
        orf.run_now = run_with_write
        orf.schedule()
        timers.pop().fn()
        check("asks for one more run after it", len(timers) == 1, timers)
        orf.run_now = lambda: runs.append(1)
        timers.pop().fn()
        check("which runs, and asks for nothing more", runs == [1, 1] and timers == [], (runs, timers))

        print("a run that fails")
        reset()
        orf.enable()

        def boom():
            raise RuntimeError("x")
        orf.run_now = boom
        orf.schedule()
        try:
            timers.pop().fn()
        except RuntimeError:
            pass
        check("doesn't leave it stuck as running", not orf._running and not orf._pending)
        orf.schedule()
        check("so the next write still sets a timer", len(timers) == 1, timers)
        timers.clear()
    finally:
        orf.threading.Timer = real_timer
        orf.run_now = real_run
        reset()

    print("every roster write path asks")
    root = Path(__file__).resolve().parents[1] / "routers"
    src = (root / "txn" / "ledger.py").read_text()
    body = src.split("def _append_transaction(", 1)[1].split("\ndef ", 1)[0]
    check("_append_transaction", "odds_refresh.schedule()" in body)
    src = (root / "roster_picks.py").read_text()
    body = src.split("def put_roster(", 1)[1].split("\ndef ", 1)[0]
    check("PUT /api/roster/{team}", "odds_refresh.schedule()" in body)
    src = (root / "injuries.py").read_text()
    body = src.split("def commit_injury_report(", 1)[1].split("\ndef ", 1)[0]
    check("POST /api/injuries/commit", "odds_refresh.schedule()" in body)
    main_src = (root.parent / "main.py").read_text()
    check("the server enables it at startup", "odds_refresh.enable()" in main_src.split("async def lifespan", 1)[1].split("yield", 1)[0])

    if FAILS:
        print(f"\n{len(FAILS)} failed: {FAILS}")
        sys.exit(1)
    print("\nall passed")


if __name__ == "__main__":
    main()
