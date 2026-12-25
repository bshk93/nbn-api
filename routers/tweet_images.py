"""Pictures on NBN Twitter: one optional image per tweet.

A tweet's picture comes from one of three places, and each is turned into a
file of the tweet's own under TWEET_IMAGES_DIR, named by a random key:

  * **A drawn card** (`card`), for the box score run's tweets. Each kind is a
    template designed here once; the tweet only names it and its subject, and
    every number on the card is read from the API's own data, never from the
    tweet. So a card can't show a price or a line the data doesn't.
      - `ticker`   {team, days}: the team's fair-value price over its last
                   `days` priced days, today's move marked (`@NBNTicker`).
      - `statline` {slug}: the player's line in the tweet's game, on his
                   team's colours, with the final score.
      - `chart`    {series, shape, ...}: any named series drawn in a generic
                   shape (line, columns, hbar, donut, compare); the series
                   and their arguments are in tweet_charts.py.
  * **A real picture we already have** (`media`): the tweet's game's box score
    screenshot for one team (`boxscore` {team}), or a player's headshot
    (`headshot` {slug}). Copied, because box score screenshots are deleted 14
    days after commit (boxscore_shots.py) and the tweet stays up longer.
  * **A member's photo**, uploaded first (`POST /api/tweets/images`) and then
    named on their tweet. An upload not used within a day is deleted.

Everything is drawn or copied once, when the tweet is posted, never when a page
or Discord asks for it: the file is then served as is, cached for good (a new
picture always gets a new key). Photos are shrunk to MAX_SIDE and stored as
JPEG; cards are PNG, since flat colour and text compress better that way and
stay sharp.

Drawing reuses the 11am Tonight card's helpers (tonight_card.py): the site's
fonts, team colours, logos and headshots.
"""
from __future__ import annotations

import io
import re
import secrets
from datetime import date as _date
from typing import Optional

from PIL import Image, ImageDraw, ImageOps

from .constants import TEAM_NAMES, TWEET_IMAGES_DIR

MAX_SIDE = 1200
NAME_RE = re.compile(r"^[0-9a-f]{16}\.(jpg|png)$")
CARD_W, CARD_H = 1200, 675

UP = (52, 199, 89)
DOWN = (255, 69, 58)
INK = (13, 17, 28)
PANEL = (22, 27, 40)
MUTED = (150, 158, 175)


class ImageError(ValueError):
    """The picture a tweet asked for can't be made; the message says why."""


# ── Files ────────────────────────────────────────────────────────────────────

def path_of(name: Optional[str]):
    """The stored file for a name, or None. The name is checked against a
    strict pattern first, so nothing from a URL reaches the path unvalidated."""
    if not name or not NAME_RE.match(name):
        return None
    p = TWEET_IMAGES_DIR / name
    return p if p.is_file() else None


def url_of(name: Optional[str]) -> Optional[str]:
    return f"/api/tweets/images/{name}" if name else None


def drop(name: Optional[str]) -> None:
    p = path_of(name)
    if p:
        p.unlink(missing_ok=True)


def _save(img: Image.Image, fmt: str) -> str:
    TWEET_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{secrets.token_hex(8)}.{'png' if fmt == 'png' else 'jpg'}"
    if fmt == "png":
        img.convert("RGB").save(TWEET_IMAGES_DIR / name, "PNG", optimize=True)
    else:
        img.convert("RGB").save(TWEET_IMAGES_DIR / name, "JPEG", quality=84, optimize=True)
    return name


def _shrink(img: Image.Image) -> Image.Image:
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        flat = Image.new("RGB", img.size, (255, 255, 255))
        flat.paste(img, mask=img.getchannel("A"))
        img = flat
    img = img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    return img


def save_photo(contents: bytes) -> str:
    """A member's upload: shrunk, flattened, stored as JPEG. Only the first
    frame of a GIF is kept."""
    from . import uploads
    try:
        img = uploads.open_image(contents, MAX_SIDE)
        img.load()
    except uploads.TooManyPixels as e:
        raise ImageError(f"That picture is too big: {e}")
    except Exception:
        raise ImageError("Could not read that picture")
    return _save(_shrink(img), "jpg")


# ── Real pictures we already have ────────────────────────────────────────────

def boxscore_photo(date: str, teams: list[str], team: str) -> str:
    """One team's box score screenshot for the tweet's game."""
    from . import boxscore_shots as shots
    if len(teams) != 2 or team not in teams:
        raise ImageError("a box score picture needs the tweet's game in `teams` and one of its two teams")
    for item in shots.list_all(date=date):
        if {item["home_team"], item["away_team"]} != set(teams):
            continue
        side = "home" if item["home_team"] == team else "away"
        for img in item["images"][side]:
            p = shots.image_path(item["id"], img["file"])
            if p:
                with Image.open(p) as src:
                    return _save(_shrink(src), "jpg")
    raise ImageError(f"no box score screenshot on file for {team} in {teams[0]} @ {teams[1]} on {date}")


def headshot_photo(slug: str) -> str:
    from .tonight_card import default_headshot
    img = default_headshot(slug)
    if img is None:
        raise ImageError(f"no headshot for {slug}")
    return _save(img, "jpg")


# ── Drawn cards ──────────────────────────────────────────────────────────────

def _colour(team: str):
    from .tonight import _team_colors
    from .tonight_card import _hex, _lift
    c = _team_colors().get(team) or {}
    return _lift(_hex(c.get("chart") or c.get("primary")), 90)


def _triangle(d: ImageDraw.ImageDraw, x: int, cy: int, size: int, up: bool, fill):
    """▲/▼ drawn, not typed: the site's fonts don't carry the glyphs."""
    h = size * 0.86
    pts = ([(x, cy + h / 2), (x + size, cy + h / 2), (x + size / 2, cy - h / 2)] if up
           else [(x, cy - h / 2), (x + size, cy - h / 2), (x + size / 2, cy + h / 2)])
    d.polygon(pts, fill=fill)


def _short_date(iso: str) -> str:
    d = _date.fromisoformat(iso)
    return f"{d.strftime('%b')} {d.day}"


def ticker_card(team: str, days: int, date: str, history: Optional[list] = None) -> Image.Image:
    """The team's price over its last `days` priced days up to `date`."""
    from .tonight_card import _font, _paste_logo, _text, WHITE, default_logo
    if history is None:
        from .fair_value import read_history
        history = read_history()
    rows = sorted((r for r in history if r["date"] <= date and team in r.get("teams", {})),
                  key=lambda r: r["date"])
    if rows and rows[-1]["date"] != date:
        raise ImageError(f"no fair-value price for {team} on {date} yet")
    rows = [r for r in rows if r.get("season") == rows[-1].get("season")][-(days + 1):] if rows else []
    if len(rows) < 3:
        raise ImageError(f"not enough fair-value history for {team} to chart")
    prices = [r["teams"][team]["price"] for r in rows]
    last, prev = rows[-1]["teams"][team], rows[-2]["teams"][team]
    move = (last["price"] / prev["price"] - 1) * 100 if prev.get("price") else 0.0
    col = _colour(team)

    img = Image.new("RGBA", (CARD_W, CARD_H), INK + (255,))
    d = ImageDraw.Draw(img)
    # Header: logo, ticker and name on the left; price and move on the right.
    _paste_logo(img, default_logo(team), 92, 92, 96)
    _text(d, (160, 50), team, _font("display", 70), anchor="la", shadow=False)
    rec = f"{last.get('w', 0)}-{last.get('l', 0)}"
    d.text((162, 128), f"{TEAM_NAMES.get(team, team)}  ·  {rec}", font=_font("text", 24), fill=MUTED)
    price_s = f"NB¥{last['price']:,.2f}"
    d.text((CARD_W - 60, 44), price_s, font=_font("display", 76), fill=WHITE, anchor="ra")
    mv_col = UP if move >= 0 else DOWN
    mv_s = f"{abs(move):.1f}%"
    f_mv = _font("display", 40)
    mv_w = d.textlength(mv_s, font=f_mv)
    d.text((CARD_W - 60, 128), mv_s, font=f_mv, fill=mv_col, anchor="ra")
    _triangle(d, int(CARD_W - 60 - mv_w - 34), 150, 24, move >= 0, mv_col)

    # Chart.
    left, right, top, bottom = 70, CARD_W - 150, 210, CARD_H - 90
    lo, hi, step = _ticks(min(prices), max(prices))
    n = len(prices)
    xs = [left + (right - left) * i / (n - 1) for i in range(n)]
    ys = [bottom - (bottom - top) * (p - lo) / (hi - lo) for p in prices]
    f_axis = _font("text", 20)
    grid = tuple(round(a + (255 - a) * 0.1) for a in INK)
    v = lo
    while v <= hi + step / 1000:
        y = bottom - (bottom - top) * (v - lo) / (hi - lo)
        d.line([(left, y), (right, y)], fill=grid, width=1)
        d.text((right + 18, y), f"{v:,.0f}" if step == int(step) else f"{v:,.1f}", font=f_axis, fill=MUTED, anchor="lm")
        v += step
    # The area under the line, in the team's colour, fading down.
    fill = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    ImageDraw.Draw(fill).polygon([(xs[0], bottom)] + list(zip(xs, ys)) + [(xs[-1], bottom)], fill=col + (255,))
    fade = Image.new("L", (1, CARD_H), 0)
    for y in range(CARD_H):
        fade.putpixel((0, y), int(max(0, min(1, (bottom - y) / (bottom - top))) * 90))
    alpha = Image.composite(fade.resize((CARD_W, CARD_H)), Image.new("L", (CARD_W, CARD_H), 0), fill.getchannel("A"))
    fill.putalpha(alpha)
    img.alpha_composite(fill)
    d = ImageDraw.Draw(img)
    d.line(list(zip(xs, ys)), fill=col + (255,), width=5, joint="curve")
    r = 9
    d.ellipse([xs[-1] - r - 4, ys[-1] - r - 4, xs[-1] + r + 4, ys[-1] + r + 4], fill=INK + (255,))
    d.ellipse([xs[-1] - r, ys[-1] - r, xs[-1] + r, ys[-1] + r], fill=mv_col + (255,))
    d.text((left, bottom + 18), _short_date(rows[0]["date"]), font=f_axis, fill=MUTED, anchor="la")
    d.text((right, bottom + 18), _short_date(rows[-1]["date"]), font=f_axis, fill=MUTED, anchor="ra")
    d.text((CARD_W // 2, CARD_H - 30), f"NBN TICKER  ·  FAIR VALUE, LAST {n - 1} DAYS",
           font=_font("text", 18), fill=MUTED, anchor="mm")
    return img


def _ticks(lo: float, hi: float) -> tuple[float, float, float]:
    """Round axis bounds and a step that gives three to six gridlines."""
    import math
    span = max(hi - lo, hi * 0.02, 0.5)
    raw = span / 4
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    return math.floor(lo / step) * step, math.ceil(hi / step) * step, step


def _find_line(games: list[dict], teams: list[str], slug: str):
    for g in games:
        if {g["home_team"], g["away_team"]} != set(teams):
            continue
        for side in ("home", "away"):
            for p in g.get(f"{side}_players") or []:
                if p.get("slug") == slug:
                    return g, side, p
    return None, None, None


def statline_card(slug: str, date: str, teams: list[str], games: Optional[list] = None) -> Image.Image:
    """The player's line in the tweet's game."""
    from .tonight import display_name
    from .tonight_card import (_background, _face, _font, _fit, _initials, _paste_logo, _text,
                               WHITE, GOLD, default_headshot, default_logo, _hex, _team_colors)
    if len(teams) != 2:
        raise ImageError("a stat line card needs the tweet's game in `teams`")
    if games is None:
        from .boxscores import get_boxscores
        games = get_boxscores(date=date, season=None)
    g, side, p = _find_line(games, teams, slug)
    if not p:
        raise ImageError(f"{slug} has no line in {teams[0]} @ {teams[1]} on {date}")
    team = g[f"{side}_team"]
    opp = g["away_team" if side == "home" else "home_team"]
    colors = _team_colors().get(team) or {}
    c1 = _hex(colors.get("primary"))
    c2 = _hex(colors.get("accent"), (20, 24, 34))
    from .tonight_card import _lift
    img = _background(_lift(c1), tuple(int(v * 0.35) for v in _lift(c1)))
    d = ImageDraw.Draw(img)
    name = display_name(p.get("player") or slug)
    ring = _lift(c2, 120)
    _face(img, default_headshot(slug), 250, 290, 150, ring, _initials(name))
    d = ImageDraw.Draw(img)

    x0 = 470
    _text(d, (x0, 70), name.upper(), _fit(d, name.upper(), "display", 78, CARD_W - x0 - 50))
    where = f"{'vs' if side == 'home' else '@'} {TEAM_NAMES.get(opp, opp)}  ·  {_short_date(date)}"
    _text(d, (x0 + 2, 160), where, _font("text", 26), fill=(230, 232, 238))

    big = [("PTS", p.get("pts")), ("REB", p.get("reb")), ("AST", p.get("ast"))]
    small = [("STL", p.get("stl")), ("BLK", p.get("blk")), ("3PM", p.get("tpm")),
             ("FG", f"{p.get('fgm', 0)}-{p.get('fga', 0)}"), ("MIN", p.get("min"))]
    f_big, f_lab = _font("display", 136), _font("text", 22)
    for i, (lab, v) in enumerate(big):
        cx = x0 + 105 + i * 230
        _text(d, (cx, 330), str(v if v is not None else 0), f_big, anchor="ms")
        d.text((cx, 352), lab, font=f_lab, fill=GOLD, anchor="mt")
    f_small = _font("display", 50)
    for i, (lab, v) in enumerate(small):
        cx = x0 + 60 + i * 140
        _text(d, (cx, 470), str(v if v is not None else 0), f_small, anchor="ms")
        d.text((cx, 484), lab, font=_font("text", 18), fill=(220, 224, 232), anchor="mt")

    # Bottom strip: the final.
    strip = Image.new("RGBA", (CARD_W, 110), (0, 0, 0, 150))
    img.alpha_composite(strip, (0, CARD_H - 110))
    d = ImageDraw.Draw(img)
    a, h = g["away_team"], g["home_team"]
    cy = CARD_H - 55
    f_sc = _font("display", 56)
    score = f"{a} {g['away_score']}  –  {g['home_score']} {h}"
    half = d.textlength(score, font=f_sc) / 2
    _paste_logo(img, default_logo(a), int(CARD_W / 2 - half - 56), cy, 64)
    _paste_logo(img, default_logo(h), int(CARD_W / 2 + half + 56), cy, 64)
    d = ImageDraw.Draw(img)
    d.text((CARD_W // 2, cy), score, font=f_sc, fill=WHITE, anchor="mm")
    d.text((CARD_W - 40, cy), "FINAL", font=_font("text", 20), fill=GOLD, anchor="rm")
    return img


# ── One tweet's picture ──────────────────────────────────────────────────────

def chart_data(tweet, date: str, cache: dict) -> dict:
    """A `chart` card's resolved series (tweet_charts.py). A player series
    falls back to the tweet's own `slug`, a team series to its `team`; a
    ranked chart highlights the tweet's `slug` and the card's `slug`/`slugs`."""
    from . import tweet_charts
    card = tweet.card
    if not card.slug and card.series in ("player.games", "player.seasons", "player.scoring"):
        card.slug = getattr(tweet, "slug", None)
    if not card.team and card.series in ("team.games", "team.price", "team.scoring"):
        card.team = getattr(tweet, "team", None)
    about = [s for s in [getattr(tweet, "slug", None), card.slug, *card.slugs] if s]
    try:
        return tweet_charts.resolve(card, tweet_charts.make_ctx(date, tweet.teams, about, cache))
    except tweet_charts.ChartError as exc:
        raise ImageError(str(exc))


def for_tweet(tweet, date: str, cache: dict) -> Optional[str]:
    """Make the picture a box-score-run tweet asked for (`card` or `media`) and
    return its stored name, or None if it asked for none. `cache` holds data
    read once per batch (the price history, the day's box scores)."""
    card, media, teams = getattr(tweet, "card", None), getattr(tweet, "media", None), tweet.teams
    if card is not None:
        if card.kind == "ticker":
            if not card.team:
                raise ImageError("a ticker card needs `team`")
            if "history" not in cache:
                from .fair_value import read_history
                cache["history"] = read_history()
            return _save(ticker_card(card.team, card.days, date, cache["history"]), "png")
        if card.kind == "statline":
            slug = card.slug or tweet.slug
            if not slug:
                raise ImageError("a stat line card needs `slug`")
            if "games" not in cache:
                from .boxscores import get_boxscores
                cache["games"] = get_boxscores(date=date, season=None)
            return _save(statline_card(slug, date, teams, cache["games"]), "png")
        if card.kind == "chart":
            from . import tweet_charts
            return _save(tweet_charts.draw(chart_data(tweet, date, cache)), "png")
    if media is not None:
        if media.kind == "boxscore":
            return boxscore_photo(date, teams, media.team or "")
        if media.kind == "headshot":
            slug = media.slug or tweet.slug
            if not slug:
                raise ImageError("a headshot needs `slug`")
            return headshot_photo(slug)
    return None
