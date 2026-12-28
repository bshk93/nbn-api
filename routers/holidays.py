"""Which holiday a date is, for the Tonight graphic and the 11am Discord card.

`holiday(day)` answers `{key, greeting: [line, line], art, bits, emoji}` or
None. `routers/tonight.py` puts it in `GET /api/tonight`, and both pictures
draw it from there, so the page and the card can't greet different days.

`art` is the big picture over the greeting and `bits` the small ones scattered
behind the matchup. Each is a file name in nbn-today's `icons/holidays/`:
the page draws `<name>.svg`, the card `<name>.png` (the same drawing,
rendered by nbn-today's `build/make_holiday_art.js`). `emoji` is for the text of
the Discord message only.

To add a holiday, add a row to `FIXED` (or a rule in `holiday`) and its art.
Only days in the season belong here: nothing draws this in the offseason.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional


def _h(key: str, first: str, second: str, emoji: str, art: Optional[str] = None, bits=()) -> dict:
    return {"key": key, "greeting": [first, second], "art": art, "bits": list(bits), "emoji": emoji}


FIXED = {
    (10, 31): _h("halloween", "Happy", "Halloween", "\U0001F383", "pumpkin", ["bat", "ghost"]),
    (12, 24): _h("christmas-eve", "Merry", "Christmas Eve", "\U0001F384", "tree", ["snowflake", "ornament"]),
    (12, 25): _h("christmas", "Merry", "Christmas", "\U0001F384", "tree", ["snowflake", "ornament"]),
    (12, 31): _h("new-years-eve", "Happy", "New Year's Eve", "\U0001F386", "firework", ["firework", "star"]),
    (1, 1): _h("new-year", "Happy", "New Year", "\U0001F386", "firework", ["firework", "star"]),
    (2, 14): _h("valentines", "Happy", "Valentine's Day", "\U0001F49D", "heart", ["heart"]),
    (3, 17): _h("st-patricks", "Happy", "St. Patrick's Day", "\u2618\uFE0F", "shamrock", ["shamrock"]),
}
# A day of remembrance, so it gets the greeting and no pictures.
MLK = _h("mlk", "Honoring", "Dr. King", "\u270A")
THANKSGIVING = _h("thanksgiving", "Happy", "Thanksgiving", "\U0001F983", "turkey", ["leaf"])
EASTER = _h("easter", "Happy", "Easter", "\U0001F430", "egg", ["egg", "egg-blue"])


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The nth `weekday` (Monday is 0) of a month."""
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def easter(year: int) -> date:
    """Western Easter (the anonymous Gregorian algorithm)."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def holiday(day: str) -> Optional[dict]:
    d = date.fromisoformat(day)
    if (d.month, d.day) in FIXED:
        return FIXED[(d.month, d.day)]
    if d == nth_weekday(d.year, 1, 0, 3):
        return MLK
    if d == nth_weekday(d.year, 11, 3, 4):
        return THANKSGIVING
    if d == easter(d.year):
        return EASTER
    return None


def greeting(h: dict) -> str:
    return " ".join(h["greeting"])
