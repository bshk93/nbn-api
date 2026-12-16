"""Daily, 11:00 ET: post the "Tonight" card to #leaguetalk.

It also posts any newly final Players of the Week or Month
(`routers.player_of_week.post_weekly`), each once, whether or not there are
games today.

All of it is `routers.tonight_card.post_tonight`; this is the timer's entry
point (`nbn-tonight.timer`). A day with no games posts nothing, and a date is
posted at most once.

    venv/bin/python post_tonight.py                      # today's game day
    venv/bin/python post_tonight.py --date 2026-11-11    # a given date
    venv/bin/python post_tonight.py --dry-run            # print the message, post nothing
"""
import argparse
import json
import sys

from routers import player_of_week, tonight_card


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", default="", help="YYYY-MM-DD; default today's game day")
    ap.add_argument("--dry-run", action="store_true", help="print the message, post nothing")
    args = ap.parse_args()
    done = tonight_card.post_tonight(args.date or None, dry_run=args.dry_run)
    print(json.dumps(done, indent=1, ensure_ascii=False))
    if not args.date:
        try:
            awards = player_of_week.post_weekly(dry_run=args.dry_run)
        except Exception as e:   # the card already went out; never fail the timer over this
            awards = [{"posted": False, "reason": f"error: {e}"}]
        print(json.dumps({"player_of_week": awards}, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
