"""The nightly designs of the "Tonight" card that aren't the players' faces.

`tonight.look_for` picks the night's look; `tonight_card.render` draws the
`sticker` one itself (the count, two stars, their lines) and hands the others
here. Each function paints the card's main area, everything above the strip of
the night's other games, from the same answer the homepage draws, so the two
match. The homepage's versions are the `th-look--*` blocks of
nbn-today/css/tonight-hero.css.

No tip times: they mean nothing in NBN (a game is played when it's streamed or
simmed). On a holiday the greeting leads the headline chip.
"""
from __future__ import annotations

from PIL import Image, ImageDraw, ImageFilter

from .tonight_card import (GOLD, H, LIVE, STRIP_H, W, WHITE, _fit, _fit_logo, _font, _mix,
                           _paste_mark, _text)

MAIN_H = H - STRIP_H
INK = (20, 18, 16)
PAPER = (243, 236, 219)
DARK = (11, 12, 16)


# ── Shared pieces ────────────────────────────────────────────────────────────

def _smooth(size, draw) -> Image.Image:
    """`draw(d, k)` on a layer twice the size, scaled down for clean edges."""
    layer = Image.new("RGBA", (size[0] * 2, size[1] * 2), (0, 0, 0, 0))
    draw(ImageDraw.Draw(layer), 2)
    return layer.resize(size, Image.LANCZOS)


def _diagonal(size, top: float, foot: float) -> Image.Image:
    """A mask of everything left of the line from `top` to `foot` (shares of the width)."""
    w, h = size
    m = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(m).polygon([(0, 0), (w * 2 * top, 0), (w * 2 * foot, h * 2), (0, h * 2)], fill=255)
    return m.resize(size, Image.LANCZOS)


def _split(size, c1, c2, top: float, foot: float, seam: int = 0) -> Image.Image:
    """Both team colours, cut on a diagonal, with a white seam between them."""
    img = Image.new("RGBA", size, c2 + (255,))
    img.paste(Image.new("RGBA", size, c1 + (255,)), (0, 0), _diagonal(size, top, foot))
    if seam:
        w, h = size
        img.alpha_composite(_smooth(size, lambda d, k: d.line(
            [(w * top * k, 0), (w * foot * k, h * k)], fill=WHITE + (255,), width=seam * k)))
    return img


def _big_logo(canvas: Image.Image, img, cx: int, cy: int, box: int):
    """A large logo with a white keyline in its own shape: a team's mark is
    often its band's own colour."""
    img = _fit_logo(img, box)
    if img is None:
        return
    k = box / max(img.size)
    if k > 1:
        img = img.resize((round(img.width * k), round(img.height * k)), Image.LANCZOS)
    pad = 12
    solid = Image.new("L", (img.width + 2 * pad, img.height + 2 * pad), 0)
    solid.paste(img.getchannel("A"), (pad, pad))
    line = solid.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.GaussianBlur(1))
    key = Image.new("RGBA", solid.size, WHITE + (0,))
    key.putalpha(line)
    x, y = cx - solid.width // 2, cy - solid.height // 2
    _over(canvas, key, x, y)
    _over(canvas, img, x + pad, y + pad)


def _over(canvas: Image.Image, img: Image.Image, x: int, y: int):
    """alpha_composite that lets the picture hang off any edge."""
    left, top = max(0, -x), max(0, -y)
    img = img.crop((left, top, min(img.width, canvas.width - x), min(img.height, canvas.height - y)))
    if img.width > 0 and img.height > 0:
        canvas.alpha_composite(img, (x + left, y + top))


def _chip(canvas: Image.Image, cx: int, y: int, ctx: dict, max_w: int = 860, fill=DARK + (232,)):
    """The headline: the greeting if there is one, the count, the date, and
    who's streaming. One dark chip, centred on `cx`."""
    feat, hol = ctx["feat"], ctx["hol"]
    d = ImageDraw.Draw(canvas)
    words = [ctx["count"], ctx["date"]]
    if hol:
        words.insert(0, " ".join(hol["greeting"]).upper())
    text = "  \u00b7  ".join(words)
    pill = ""
    if feat.get("stream"):
        # Its own case: upper-cased, "That1gal" reads as "THATIGAL".
        pill = "STREAM" + (f" \u00b7 {feat['streamer']}" if feat.get("streamer") else "")
    pic = ctx["art"](hol["art"]) if hol and hol.get("art") else None
    pic_w = 52 if pic is not None else 0
    pf = _font("display", 24)
    pw = int(d.textlength(pill, font=pf)) + 50 if pill else 0
    f = _fit(d, text, "display", 30, max_w - pw - pic_w - 60)
    tw = int(d.textlength(text, font=f))
    w = tw + 40 + pic_w + (pw + 8 if pw else 0)
    x = cx - w // 2
    canvas.alpha_composite(_smooth((w, 50), lambda q, k: q.rounded_rectangle(
        [0, 0, w * k - 1, 50 * k - 1], radius=6 * k, fill=fill)), (x, y))
    if pic is not None:
        pic = _fit_logo(pic, 42)
        canvas.alpha_composite(pic, (x + 14 + (42 - pic.width) // 2, y + (50 - pic.height) // 2))
    d = ImageDraw.Draw(canvas)
    d.text((x + 20 + pic_w, y + 25), text, font=f, fill=WHITE, anchor="lm")
    if pill:
        x0 = x + w - pw - 8
        d.rounded_rectangle([x0, y + 8, x0 + pw, y + 42], radius=5, fill=LIVE + (255,))
        d.ellipse([x0 + 13, y + 19, x0 + 25, y + 31], fill=WHITE)
        d.text((x0 + 34, y + 25), pill, font=pf, fill=WHITE, anchor="lm")


def _story(canvas: Image.Image, cx: int, y: int, ctx: dict, max_w: int):
    if ctx["story"]:
        d = ImageDraw.Draw(canvas)
        _text(d, (cx, y), ctx["story"], _fit(d, ctx["story"], "display", 30, max_w), fill=GOLD, anchor="mm")


def _sides(feat: dict):
    """(side, team, city, record, place) for away then home."""
    for s in ("away", "home"):
        team = feat[s]
        yield (s, team, ((feat.get("city") or {}).get(s) or team).upper(),
               (feat.get("records") or {}).get(s, ""), ((feat.get("place") or {}).get(s) or "").upper())


# ── The looks ────────────────────────────────────────────────────────────────

def court(ctx: dict) -> Image.Image:
    """The floor from above: each end in a team's colour, both marks at half court."""
    c = {"away": ctx["c1"], "home": ctx["c2"]}
    canvas = Image.new("RGBA", (W, H), (217, 165, 102, 255))
    d = ImageDraw.Draw(canvas)
    for i, y in enumerate(range(0, MAIN_H, 18)):
        d.rectangle([0, y, W, y + 17], fill=_mix((222, 173, 111), (203, 150, 86), (i * 7 % 5) / 5) + (255,))
        d.line([(0, y + 17), (W, y + 17)], fill=(150, 105, 55, 90))
        for x in range((i * 137) % 300 - 300, W, 300):
            d.line([(x, y), (x, y + 17)], fill=(150, 105, 55, 120))
    end, mid, cy, r = 66, W // 2, 300, 150

    def lines(q, k):
        w = 5 * k
        q.line([(mid * k, 0), (mid * k, MAIN_H * k)], fill=WHITE, width=w)
        for s, sign, x0 in (("away", 1, end), ("home", -1, W - end)):
            def box(a, b, y0, y1):
                return [min(x0 + sign * a, x0 + sign * b) * k, y0 * k, max(x0 + sign * a, x0 + sign * b) * k, y1 * k]
            q.rectangle(box(0, 210, cy - 122, cy + 122), fill=c[s] + (255,), outline=WHITE, width=w)
            # The three-point line: straight from the baseline, then the arc.
            a, b = (270, 90) if s == "away" else (90, 270)
            q.arc(box(-60, 350, cy - 205, cy + 205), a, b, fill=WHITE, width=w)
            for y in (cy - 205, cy + 203):
                q.line([(x0 * k, y * k), ((x0 + sign * 145) * k, y * k)], fill=WHITE, width=w)
            q.arc(box(140, 280, cy - 70, cy + 70), a, b, fill=WHITE, width=w)
            q.rectangle([0 if s == "away" else (W - end) * k, 0, end * k if s == "away" else W * k, MAIN_H * k],
                        fill=c[s] + (255,))
        q.pieslice([(mid - r) * k, (cy - r) * k, (mid + r) * k, (cy + r) * k], 90, 270, fill=c["away"] + (255,))
        q.pieslice([(mid - r) * k, (cy - r) * k, (mid + r) * k, (cy + r) * k], 270, 90, fill=c["home"] + (255,))
        q.line([(mid * k, (cy - r) * k), (mid * k, (cy + r) * k)], fill=WHITE, width=w)
        q.ellipse([(mid - r) * k, (cy - r) * k, (mid + r) * k, (cy + r) * k], outline=WHITE, width=w)

    canvas.alpha_composite(_smooth((W, MAIN_H), lines))
    for s, team, name, rec, place in _sides(ctx["feat"]):
        sign = -1 if s == "away" else 1
        _big_logo(canvas, ctx["logo"](team), mid + sign * 72, cy, 112)
        # The city down its own baseline, read from the court's middle.
        f = _fit(ImageDraw.Draw(canvas), name, "display", 50, MAIN_H - 60)
        strip = Image.new("RGBA", (MAIN_H, end), (0, 0, 0, 0))
        ImageDraw.Draw(strip).text((MAIN_H // 2, end // 2), name, font=f, fill=WHITE, anchor="mm")
        strip = strip.rotate(-90 * sign, expand=True)
        canvas.alpha_composite(strip, (0 if s == "away" else W - end, 0))
        text = f"{team} {rec}" + (f"  \u00b7  {place}" if place else "")
        d = ImageDraw.Draw(canvas)
        f = _font("display", 28)
        w = int(d.textlength(text, font=f)) + 36
        x = end + 24 if s == "away" else W - end - 24 - w
        plate = Image.new("RGBA", (w, 46), DARK + (232,))
        canvas.alpha_composite(plate, (x, MAIN_H - 66))
        ImageDraw.Draw(canvas).text((x + w // 2, MAIN_H - 43), text, font=f, fill=WHITE, anchor="mm")
    _chip(canvas, mid, 20, ctx)
    return canvas


def tape(ctx: dict) -> Image.Image:
    """The two teams line by line, the better number lit."""
    feat, mid, half = ctx["feat"], W // 2, 250
    canvas = Image.new("RGBA", (W, H), DARK + (255,))
    d = ImageDraw.Draw(canvas)
    d.rectangle([0, 0, mid - half, H], fill=ctx["c1"] + (255,))
    d.rectangle([mid + half, 0, W, H], fill=ctx["c2"] + (255,))
    for s, team, _name, _rec, place in _sides(feat):
        cx = (mid - half) // 2 if s == "away" else W - (mid - half) // 2
        _paste_mark(canvas, ctx["mark"](team), cx, 230, 330)
        _big_logo(canvas, ctx["logo"](team), cx, 215, 220)
        d = ImageDraw.Draw(canvas)
        _text(d, (cx, 400), team, _font("display", 92), anchor="mm")
        _text(d, (cx, 465), place, _fit(d, place, "display", 30, 310), anchor="mm")
    _chip(canvas, mid, 16, ctx, max_w=1000)
    d = ImageDraw.Draw(canvas)
    y, step = 84, 68
    for row in feat.get("tape") or []:
        d.line([(mid - half + 30, y), (mid + half - 30, y)], fill=(48, 50, 58, 255), width=2)
        d.text((mid, y + step // 2), row["label"].upper(), font=_font("display", 24), fill=(178, 182, 192), anchor="mm")
        for s, x in (("away", mid - 150), ("home", mid + 150)):
            d.text((x, y + step // 2), row[s].upper(), font=_fit(d, row[s].upper(), "display", 46, 170),
                   fill=GOLD if row.get("best") == s else WHITE, anchor="mm")
        y += step
    p = (feat.get("line") or {}).get("p_home")
    if p is not None:
        x0, x1 = mid - half + 30, mid + half - 30
        home = round(p * 100)
        cut = x1 - round((x1 - x0) * p)
        d.rectangle([x0, y + 8, cut, y + 46], fill=ctx["c1"] + (255,))
        d.rectangle([cut, y + 8, x1, y + 46], fill=ctx["c2"] + (255,))
        d.rectangle([x0, y + 8, x1, y + 46], outline=WHITE, width=2)
        d.line([(cut, y + 8), (cut, y + 46)], fill=WHITE, width=3)
        f = _font("display", 26)
        d.text((x0 + 14, y + 27), f"{100 - home}%", font=f, fill=WHITE, anchor="lm")
        d.text((x1 - 14, y + 27), f"{home}%", font=f, fill=WHITE, anchor="rm")
        d.text((mid, y + 64), "CHANCE TO WIN", font=_font("display", 20), fill=(178, 182, 192), anchor="mm")
    return canvas


def ticket(ctx: dict) -> Image.Image:
    """The featured game as a ticket, the night's other games on its stub."""
    feat = ctx["feat"]
    canvas = Image.new("RGBA", (W, H), (21, 23, 29, 255))
    tw, th, stub = 1100, 470, 270
    main = tw - stub
    t = Image.new("RGBA", (tw, th), PAPER + (255,))
    face = _split((main, th), ctx["c1"], ctx["c2"], 0.60, 0.35, seam=5)
    _paste_mark(face, ctx["mark"](feat["away"]), 190, th // 2, 400)
    _paste_mark(face, ctx["mark"](feat["home"]), main - 200, th // 2, 400)
    t.paste(face, (0, 0))
    d = ImageDraw.Draw(t)
    sides = list(_sides(feat))
    label = "GAME OF THE NIGHT"
    d.text((54, 48), label, font=_font("display", 30), fill=WHITE, anchor="lm")
    if feat.get("stream"):
        pill = "STREAM" + (f" \u00b7 {feat['streamer']}" if feat.get("streamer") else "")
        x = 54 + int(d.textlength(label, font=_font("display", 30))) + 20
        w = int(d.textlength(pill, font=_font("display", 24))) + 48
        d.rounded_rectangle([x, 30, x + w, 66], radius=5, fill=LIVE + (255,))
        d.ellipse([x + 13, 42, x + 25, 54], fill=WHITE)
        d.text((x + 33, 48), pill, font=_font("display", 24), fill=WHITE, anchor="lm")
    big = min((_fit(d, s, "display", 124, main - 110) for s in (sides[0][2], "AT " + sides[1][2])), key=lambda f: f.size)
    _text(d, (54, 144), sides[0][2], big, anchor="lm")
    _text(d, (54, 254), "AT", big, fill=GOLD, anchor="lm")
    _text(d, (54 + d.textlength("AT ", font=big), 254), sides[1][2], big, anchor="lm")
    x = 54
    fields = [(team, rec) for _s, team, _n, rec, _p in sides]
    line = feat.get("line") or {}
    if line:
        fields.append(("LINE", f"{line['fav']} \u2013{line['spread']:g}" if line.get("fav") else "PICK 'EM"))
    fields.append(("DATE", ctx["date"]))
    for k, v in fields:
        d.text((x, 368), k, font=_font("display", 24), fill=(255, 255, 255, 215), anchor="lm")
        _text(d, (x, 408), v, _font("display", 42), anchor="lm")
        x += max(150, int(d.textlength(v, font=_font("display", 42))) + 44)
    # The stub.
    sx = main + 28
    hol = ctx["hol"]
    if hol:
        for i, w_ in enumerate(hol["greeting"]):
            d.text((sx, 48 + i * 44), w_.upper(), font=_fit(d, w_.upper(), "display", 44, stub - 50), fill=(176, 24, 40), anchor="lm")
        d.text((sx, 148), ctx["count"], font=_fit(d, ctx["count"], "display", 32, stub - 50), fill=INK, anchor="lm")
        y = 188
    else:
        n, _, words = ctx["count"].partition(" ")
        d.text((sx, 76), n, font=_font("display", 124), fill=INK, anchor="lm")
        d.text((sx, 154), words, font=_font("display", 34), fill=INK, anchor="lm")
        y = 194
    rest = ctx["rest"]
    room = (th - 100 - y) // 26
    cols = 1 if len(rest) <= room else 2
    # Two columns carry a full slate (15 games is 14 here).
    f = _font("display", 24 if cols == 1 else 19)
    for i, g in enumerate(rest[:room * cols]):
        d.text((sx + (i // room) * 112, y + (i % room) * 26 + 10), f"{g['away']} @ {g['home']}", font=f, fill=INK, anchor="lm")
    x, i = sx, 0
    crest = ctx["crest"]
    if crest is not None:
        t.alpha_composite(crest, (tw - 38 - crest.width, th - 56 - crest.height // 2))
    while x < tw - (110 if crest is not None else 30):
        w = (4, 2, 6, 2, 3, 5)[i % 6]
        d.rectangle([x, th - 84, x + w - 1, th - 28], fill=INK)
        x += w + (3, 4, 2, 5)[i % 4]
        i += 1
    # The tear line, and a notch at each end of it and of the ticket.
    for y in range(10, th - 6, 18):
        d.rectangle([main - 2, y, main + 1, y + 9], fill=(21, 23, 29))
    holes = Image.new("L", (tw * 2, th * 2), 255)
    h = ImageDraw.Draw(holes)
    for cx, cy, r in ((0, th / 2, 26), (tw, th / 2, 26), (main, 0, 14), (main, th, 14)):
        h.ellipse([(cx - r) * 2, (cy - r) * 2, (cx + r) * 2, (cy + r) * 2], fill=0)
    t.putalpha(holes.resize((tw, th), Image.LANCZOS))
    t = t.rotate(1.6, Image.BICUBIC, expand=True)
    x, y = (W - t.width) // 2, (MAIN_H - t.height) // 2 + 2
    shade = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    shade.paste(Image.new("RGBA", t.size, (0, 0, 0, 170)), (x, y + 12), t.getchannel("A"))
    canvas.alpha_composite(shade.filter(ImageFilter.GaussianBlur(12)))
    canvas.alpha_composite(t, (x, y))
    return canvas


def clash(ctx: dict) -> Image.Image:
    """Two enormous logos meeting on the diagonal."""
    feat, foot = ctx["feat"], 118
    size = (W, MAIN_H)
    away = Image.new("RGBA", size, ctx["c1"] + (255,))
    home = Image.new("RGBA", size, ctx["c2"] + (255,))
    _big_logo(away, ctx["logo"](feat["away"]), 300, 258, 450)
    _big_logo(home, ctx["logo"](feat["home"]), W - 300, 258, 450)
    home.paste(away, (0, 0), _diagonal(size, 0.57, 0.43))
    home.alpha_composite(_smooth(size, lambda d, k: d.line(
        [(W * 0.57 * k, 0), (W * 0.43 * k, MAIN_H * k)], fill=WHITE, width=9 * k)))
    canvas = Image.new("RGBA", (W, H), DARK + (255,))
    canvas.paste(home, (0, 0))
    canvas.alpha_composite(Image.new("RGBA", (W, foot), DARK + (225,)), (0, MAIN_H - foot))
    for s, team, _n, rec, place in _sides(feat):
        d = ImageDraw.Draw(canvas)
        left = s == "away"
        x, y = (34 if left else W - 34), MAIN_H - foot // 2
        f = _font("display", 84)
        _text(d, (x, y), team, f, anchor="lm" if left else "rm")
        x2 = x + (1 if left else -1) * (int(d.textlength(team, font=f)) + 18)
        _text(d, (x2, y - 17), rec, _font("display", 34), anchor="lm" if left else "rm")
        _text(d, (x2, y + 19), place, _font("display", 20), fill=(205, 208, 216), anchor="lm" if left else "rm", shadow=False)
    _story(canvas, W // 2, MAIN_H - foot // 2, ctx, 460)
    _chip(canvas, W // 2, 18, ctx)
    return canvas


DRAW = {"court": court, "tape": tape, "ticket": ticket, "clash": clash}
