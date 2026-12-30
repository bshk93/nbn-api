"""Same-origin player headshots — `GET /api/players/{slug}/headshot` and `/cutout`.

Most bios' `photo_url` is hotlinked from basketball-reference, which sends no
CORS headers. An <img> can show it, but a canvas that draws it is tainted and
can't be exported, so the quadrant chart creator on /frivolities had no way to
make a PNG. This serves the same picture from our own origin.

Three things it must keep doing, pinned by tests/test_headshots.py:

- **It only ever fetches the URL on the bio.** The caller names a slug, never a
  URL, so this can't be used as an open proxy.
- **The cache is keyed by the URL, not just the slug**
  (`{slug}-{sha1(url)[:10]}.jpg`), so a bio that gets a better photo serves it
  on the next request instead of the old one forever.
- **A failure is a 404, and it is remembered for an hour.** The page draws
  initials on a 404; a dead URL shouldn't be fetched again on every view.
- **Fetches to one host are paced** (`HOST_INTERVAL`). Sports-Reference jails
  a client past ~20 requests a minute, and a first view of a 20-face chart
  would otherwise be exactly that burst. `fetch_headshots.py` warms the whole
  cache once at the same pace, so a page view is nearly always a cache hit.

`/cutout` is a second picture, for the big faces on the Tonight graphic: ESPN's
transparent one (id from irl-ids.json, the IRL feed's map), sharp where the
bio's 120px photo is not, and with no white behind it. It is cropped to the
head, because it wears his real-life team's jersey. A player with no ESPN id or
photo gets the plain headshot there, or with `?clear=1` (the Discord cards, which
sit on dark) that headshot with its white background taken out. Most free agents
are in that group: the IRL feed only maps rostered players.
"""
from __future__ import annotations

import hashlib
import io
import threading
import time
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from .constants import HEADSHOTS_DIR, IRL_IDS_FILE, PLAYER_BIOS_FILE, logger
from .storage import _load_json

router = APIRouter()

SIZE = 160                  # px, square
MAX_BYTES = 3 * 1024 * 1024
TIMEOUT = 8.0
FAIL_TTL = 3600             # seconds a failed fetch is remembered
HOST_INTERVAL = 3.5         # seconds between fetches to one host (~17/min)
USER_AGENT = "nbn.today-headshots/1.0"   # a plain token: some CDNs 403 a UA containing a URL

CUTOUT_URL = "https://a.espncdn.com/i/headshots/nba/players/full/{}.png"
CUTOUT_BOTTOM = 0.72        # of the photo's height: the neck, above most of the jersey
CUTOUT_HEADROOM = 0.04      # left above the hair

CLEAR_WHITE = 238           # a pixel this light in every channel is background
CLEAR_MIN = 0.05            # of the photo: less than this and it isn't on white

_headshots_lock = threading.Lock()
_cutouts_lock = threading.Lock()   # its own, so a cut-out never waits on HOST_INTERVAL
_failed: dict[str, float] = {}   # cache path name → retry-after timestamp
_last_fetch: dict[str, float] = {}   # host → when it was last fetched from


def _pace(url: str):
    """Sleep until HOST_INTERVAL has passed since the last fetch to this host.
    Called under _headshots_lock, so fetches are serial and the pacing is real; cache
    hits never take the lock, so they don't wait behind it."""
    host = urlsplit(url).hostname or ""
    wait = _last_fetch.get(host, 0) + HOST_INTERVAL - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_fetch[host] = time.time()


def _fetch(url: str) -> bytes:
    """Download the image. Split out so tests can patch the network away."""
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True,
                      headers={"User-Agent": USER_AGENT}) as client:
        with client.stream("GET", url) as r:
            r.raise_for_status()
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_BYTES:
                    raise ValueError("image too large")
            return bytes(buf)


def _square_jpeg(data: bytes) -> bytes:
    """Crop to a square and shrink. Headshots are portraits with the face near
    the top, so a tall image is cropped from just below its top edge rather
    than its middle (which would cut the chin off and keep the chest)."""
    from PIL import Image
    from . import uploads
    img = uploads.open_image(data, SIZE).convert("RGB")
    w, h = img.size
    if h > w:
        top = min(h - w, round(h * 0.06))
        img = img.crop((0, top, w, top + w))
    elif w > h:
        left = (w - h) // 2
        img = img.crop((left, 0, left + h, h))
    img = img.resize((SIZE, SIZE), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


def _cache_name(slug: str, url: str) -> str:
    return f"{slug}-{hashlib.sha1(url.encode()).hexdigest()[:10]}.jpg"


def headshot_path(slug: str):
    """The cached file for a slug, fetching it if needed. Raises 404 when there
    is no usable photo."""
    bio = _load_json(PLAYER_BIOS_FILE, {}).get(slug)
    url = (bio or {}).get("photo_url") or ""
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=404, detail="No photo")

    name = _cache_name(slug, url)
    path = HEADSHOTS_DIR / name
    if path.exists():
        return path

    with _headshots_lock:
        if path.exists():
            return path
        if _failed.get(name, 0) > time.time():
            raise HTTPException(status_code=404, detail="Photo unavailable")
        _pace(url)
        try:
            jpeg = _square_jpeg(_fetch(url))
        except Exception as e:   # network, HTTP status, not an image, too big
            logger.info("headshot %s: fetch failed (%s)", slug, e)
            _failed[name] = time.time() + FAIL_TTL
            raise HTTPException(status_code=404, detail="Photo unavailable")
        HEADSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        # The old photo, if the bio's URL changed. The hash check keeps a
        # longer slug sharing this prefix ("smith-john-2") out of the sweep.
        for old in HEADSHOTS_DIR.glob(f"{slug}-*.jpg"):
            rest = old.name[len(slug) + 1:-4]
            if old.name != name and len(rest) == 10 and all(c in "0123456789abcdef" for c in rest):
                old.unlink(missing_ok=True)
        tmp = path.with_name(f".{name}.tmp")
        tmp.write_bytes(jpeg)
        tmp.replace(path)
        _failed.pop(name, None)
    return path


def _head_webp(data: bytes) -> bytes:
    """The square around the head, transparency kept."""
    from . import uploads
    img = uploads.open_image(data, SIZE).convert("RGBA")
    alpha = img.getchannel("A")
    if alpha.getextrema()[0] == 255:
        raise ValueError("not a cut-out")
    w, h = img.size
    top = max(0, alpha.getbbox()[1] - round(h * CUTOUT_HEADROOM))
    side = round(h * CUTOUT_BOTTOM) - top
    if side < h // 3:
        raise ValueError("no head where one should be")
    left = (w - side) // 2
    out = io.BytesIO()
    img.crop((left, top, left + side, top + side)).save(out, "WEBP", quality=85)
    return out.getvalue()


def cutout_path(slug: str):
    """The cached cut-out for a slug, fetching it if needed. 404 when there is none."""
    espn_id = str(_load_json(IRL_IDS_FILE, {}).get("nba", {}).get(slug) or "")
    if not espn_id.isdigit():
        raise HTTPException(status_code=404, detail="No cut-out")
    name = f"{slug}-cutout-{espn_id}.webp"
    path = HEADSHOTS_DIR / name
    if path.exists():
        return path
    with _cutouts_lock:
        if path.exists():
            return path
        if _failed.get(name, 0) > time.time():
            raise HTTPException(status_code=404, detail="Cut-out unavailable")
        try:
            webp = _head_webp(_fetch(CUTOUT_URL.format(espn_id)))
        except Exception as e:   # network, HTTP status, not an image, too big
            logger.info("cutout %s: fetch failed (%s)", slug, e)
            _failed[name] = time.time() + FAIL_TTL
            raise HTTPException(status_code=404, detail="Cut-out unavailable")
        HEADSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{name}.tmp")
        tmp.write_bytes(webp)
        tmp.replace(path)
    return path


def _clear_webp(data: bytes) -> bytes:
    """A headshot with the white behind it made transparent.

    Only white joined to the top edge or the upper sides goes, so teeth, a
    headband and a white jersey stay. Raises when there is little of it: that
    photo has some other background."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
    with Image.open(io.BytesIO(data)) as src:
        img = src.convert("RGB")
    w, h = img.size
    r, g, b = img.split()
    darkest = ImageChops.darker(ImageChops.darker(r, g), b)
    # One pixel of margin on three sides, so a single fill reaches both sides
    # of a head that touches the top.
    mask = Image.new("L", (w + 2, h + 1), 0)
    mask.paste(darkest.point(lambda v: 255 if v >= CLEAR_WHITE else 0), (1, 1))
    side = round(h * 0.6)
    ImageDraw.Draw(mask).line([(0, side), (0, 0), (w + 1, 0), (w + 1, side)], fill=255)
    ImageDraw.floodfill(mask, (0, 0), 128)
    behind = mask.crop((1, 1, w + 1, h + 1)).point(lambda v: 255 if v == 128 else 0)
    if behind.histogram()[255] < CLEAR_MIN * w * h:
        raise ValueError("no white background")
    # In by a pixel, then softened: the edge pixels are part white.
    img.putalpha(ImageChops.invert(behind).filter(ImageFilter.MinFilter(3))
                 .filter(ImageFilter.GaussianBlur(0.8)))
    out = io.BytesIO()
    img.save(out, "WEBP", quality=88)
    return out.getvalue()


def cleared_path(slug: str):
    """The cached headshot without its white background. 404 when there is no
    photo, or no white to take out."""
    src = headshot_path(slug)
    name = f"{slug}-clear-{src.stem[-10:]}.webp"
    path = HEADSHOTS_DIR / name
    if path.exists():
        return path
    with _cutouts_lock:
        if path.exists():
            return path
        if _failed.get(name, 0) > time.time():
            raise HTTPException(status_code=404, detail="No white background")
        try:
            webp = _clear_webp(src.read_bytes())
        except Exception as e:
            logger.info("clear headshot %s: %s", slug, e)
            _failed[name] = time.time() + FAIL_TTL
            raise HTTPException(status_code=404, detail="No white background")
        for old in HEADSHOTS_DIR.glob(f"{slug}-clear-*.webp"):
            old.unlink(missing_ok=True)
        tmp = path.with_name(f".{name}.tmp")
        tmp.write_bytes(webp)
        tmp.replace(path)
    return path


STICKER = 480          # the head's box inside a sticker, in pixels


def sticker(cut):
    """A cut-out as a die-cut sticker: a thick white edge that runs smoothly
    round the hair, and a rounded neck. Upright; whoever draws it tilts it."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
    pad, n = 40, STICKER
    size = n + 2 * pad
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    img.paste(cut.convert("RGBA").resize((n, n), Image.LANCZOS), (pad, pad))
    neck = Image.new("L", img.size, 0)
    d = ImageDraw.Draw(neck)
    bottom = pad + n
    d.rectangle([0, 0, size, bottom - 36], fill=255)
    d.ellipse([size // 2 - 175, bottom - 92, size // 2 + 175, bottom], fill=255)
    img.putalpha(ImageChops.multiply(img.getchannel("A"), neck))
    # Grown and blurred at half size: a curl closes over instead of leaving a
    # ragged edge, and it costs a quarter of the work.
    edge = img.getchannel("A").resize((size // 2, size // 2)).point(lambda v: 255 if v > 90 else 0)
    for _ in range(5):
        edge = edge.filter(ImageFilter.MaxFilter(5))
    edge = edge.filter(ImageFilter.GaussianBlur(5)).point(lambda v: 255 if v > 140 else 0)
    edge = edge.resize(img.size, Image.BICUBIC).filter(ImageFilter.GaussianBlur(3))
    edge = edge.point(lambda v: max(0, min(255, (v - 100) * 5)))
    out = Image.new("RGBA", img.size, (255, 255, 255, 0))
    out.putalpha(edge)
    out.alpha_composite(img)
    return out.crop(out.getchannel("A").getbbox())


def sticker_path(slug: str):
    """The cached sticker, made from his cut-out. 404 when he has none."""
    from PIL import Image
    src = cutout_path(slug)
    path = src.with_name(src.name.replace("-cutout-", "-sticker-"))
    if path.exists():
        return path
    with _cutouts_lock:
        if not path.exists():
            tmp = path.with_name(f".{path.name}.tmp")
            with Image.open(src) as img:
                sticker(img).save(tmp, "WEBP", quality=88)
            tmp.replace(path)
    return path


@router.get("/api/players/{slug}/cutout")
def get_cutout(slug: str, sticker: bool = False, clear: bool = False):
    """His cut-out (`sticker=1`: with its white edge), or the plain headshot
    when he has none (`clear=1`: with its white background taken out)."""
    try:
        return FileResponse(str(sticker_path(slug) if sticker else cutout_path(slug)), media_type="image/webp",
                            headers={"Cache-Control": "public, max-age=86400"})
    except HTTPException:
        if clear:
            try:
                return FileResponse(str(cleared_path(slug)), media_type="image/webp",
                                    headers={"Cache-Control": f"public, max-age={FAIL_TTL}"})
            except HTTPException:
                pass
        # An hour, so a cut-out that failed to load once is picked up later.
        return FileResponse(str(headshot_path(slug)), media_type="image/jpeg",
                            headers={"Cache-Control": f"public, max-age={FAIL_TTL}"})


@router.get("/api/players/{slug}/headshot")
def get_headshot(slug: str):
    return FileResponse(str(headshot_path(slug)), media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})
