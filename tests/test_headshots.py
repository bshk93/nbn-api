"""Same-origin headshots — routers/headshots.py, behind the /frivolities PNG export.

Pinned:

  * **Only the bio's URL is ever fetched.** The route takes a slug; there is
    no way for a caller to name a URL.
  * **The cache follows the URL.** A bio's new photo is fetched and served on
    the next request, and the old file is removed.
  * **A missing or broken photo is a 404, remembered for an hour,** so the page
    falls back to initials and a dead URL isn't refetched on every view.

The network is patched out and the cache points at a temp dir.

    venv/bin/python -m tests.test_headshots
"""
from __future__ import annotations

import inspect
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
from PIL import Image  # noqa: E402
import routers.headshots as hs  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def raises(name, status, fn):
    try:
        fn()
    except HTTPException as e:
        check(f"{name} → {status}", e.status_code == status)
        return
    check(f"{name} → {status}", False)


def png(w, h):
    out = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(out, "PNG")
    return out.getvalue()


TMP = Path(tempfile.mkdtemp())
hs.HEADSHOTS_DIR = TMP
BIOS = {
    "curry-stephen": {"photo_url": "https://example.test/curry.jpg"},
    "curry-stephen-2": {"photo_url": "https://example.test/other.jpg"},
    "no-photo": {"photo_url": ""},
    "local-photo": {"photo_url": "file:///etc/passwd"},
    "broken": {"photo_url": "https://example.test/404.jpg"},
}
hs._load_json = lambda path, default: BIOS

FETCHED = []


def fake_fetch(url):
    FETCHED.append(url)
    if "404" in url:
        raise RuntimeError("HTTP 404")
    return png(180, 270)


hs._fetch = fake_fetch
hs.HOST_INTERVAL = 0

print("the route takes a slug and nothing else")
check("get_headshot's only parameter is slug",
      list(inspect.signature(hs.get_headshot).parameters) == ["slug"])

print("\nfetch and cache")
p1 = hs.headshot_path("curry-stephen")
check("fetches the bio's URL", FETCHED == ["https://example.test/curry.jpg"])
with Image.open(p1) as img:
    check("served square at SIZE", img.size == (hs.SIZE, hs.SIZE))
    check("served as JPEG", img.format == "JPEG")
hs.headshot_path("curry-stephen")
check("a second request is a cache hit", len(FETCHED) == 1)

print("\na new photo on the bio")
hs.headshot_path("curry-stephen-2")
BIOS["curry-stephen"]["photo_url"] = "https://example.test/curry-new.jpg"
p2 = hs.headshot_path("curry-stephen")
check("the new URL is fetched", FETCHED[-1] == "https://example.test/curry-new.jpg")
check("under a different cache name", p2.name != p1.name)
check("the old file is removed", not p1.exists())
check("a longer slug sharing the prefix is left alone",
      len(list(TMP.glob("curry-stephen-2-*.jpg"))) == 1)

print("\nno usable photo")
raises("an empty photo_url", 404, lambda: hs.headshot_path("no-photo"))
raises("a non-http photo_url", 404, lambda: hs.headshot_path("local-photo"))
raises("an unknown slug", 404, lambda: hs.headshot_path("nobody"))
check("none of those fetched anything", "file:///etc/passwd" not in FETCHED)

print("\na broken photo")
n = len(FETCHED)
raises("a failed fetch", 404, lambda: hs.headshot_path("broken"))
raises("asked again", 404, lambda: hs.headshot_path("broken"))
check("is fetched once, not on every view", len(FETCHED) == n + 1)

print("\nthe cut-out")
ESPN = {"nba": {"curry-stephen": "3975", "broken": "404", "opaque": "7", "odd": "../x"}}
hs._load_json = lambda path, default: ESPN if path == hs.IRL_IDS_FILE else BIOS


def fake_cutout(url):
    FETCHED.append(url)
    if "404" in url:
        raise RuntimeError("HTTP 404")
    out = io.BytesIO()
    img = Image.new("RGBA", (600, 436), (0, 0, 0, 255 if "/7." in url else 0))
    img.paste((200, 30, 30, 255), (200, 40, 400, 436))
    img.save(out, "PNG")
    return out.getvalue()


hs._fetch = fake_cutout
n = len(FETCHED)
c = hs.cutout_path("curry-stephen")
check("comes from ESPN by the IRL id", FETCHED[n:] == [hs.CUTOUT_URL.format("3975")])
with Image.open(c) as img:
    check("a square that keeps its transparency", img.width == img.height
          and img.convert("RGBA").getpixel((2, 2))[3] == 0)
hs.cutout_path("curry-stephen")
check("a second request is a cache hit", len(FETCHED) == n + 1)
BIOS["curry-stephen"]["photo_url"] = "https://example.test/curry-3.jpg"
hs._fetch = fake_fetch
hs.headshot_path("curry-stephen")
hs._fetch = fake_cutout
check("a new headshot leaves the cut-out alone", c.exists())
n = len(FETCHED)
raises("no ESPN id", 404, lambda: hs.cutout_path("no-photo"))
raises("an id that isn't a number", 404, lambda: hs.cutout_path("odd"))
check("neither fetched anything", len(FETCHED) == n)
raises("a photo that isn't a cut-out", 404, lambda: hs.cutout_path("opaque"))
raises("a failed fetch", 404, lambda: hs.cutout_path("broken"))
raises("asked again", 404, lambda: hs.cutout_path("broken"))
check("is fetched once", len(FETCHED) == n + 2)
check("the route serves the cut-out", hs.get_cutout("curry-stephen").media_type == "image/webp")

print("\nno cut-out, so the white comes out of the headshot")


def on_white(url):
    """A head on white with a white headband inside it."""
    FETCHED.append(url)
    img = Image.new("RGB", (160, 160), "white")
    img.paste((120, 80, 60), (40, 0, 120, 160))
    img.paste("white", (50, 30, 110, 45))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


hs._fetch = on_white
BIOS["free-agent"] = {"photo_url": "https://example.test/fa.jpg"}
r = hs.get_cutout("free-agent", clear=True)
check("clear=1 serves a transparent picture", r.media_type == "image/webp")
with Image.open(r.path) as img:
    px = img.convert("RGBA")
    check("both sides of the head are clear", px.getpixel((5, 5))[3] == 0 and px.getpixel((155, 5))[3] == 0)
    check("the head and the white inside it are kept",
          px.getpixel((80, 80))[3] == 255 and px.getpixel((80, 37))[3] == 255)
check("without it, the plain headshot as before", hs.get_cutout("free-agent").media_type == "image/jpeg")
BIOS["free-agent"]["photo_url"] = "https://example.test/fa-2.jpg"
new = hs.cleared_path("free-agent")
check("a new photo replaces the old one", list(TMP.glob("free-agent-clear-*")) == [new])
hs._fetch = fake_fetch
BIOS["on-red"] = {"photo_url": "https://example.test/red.jpg"}
check("a photo that isn't on white is left as it is",
      hs.get_cutout("on-red", clear=True).media_type == "image/jpeg")
hs._fetch = fake_fetch
from PIL import Image as _I  # noqa: E402
st = _I.open(hs.sticker_path("curry-stephen")).convert("RGBA")
check("the sticker keeps its transparency and gains a white edge",
      st.getchannel("A").getextrema() == (0, 255) and st.width > hs.STICKER // 3)
check("and is made once", hs.sticker_path("curry-stephen") == hs.sticker_path("curry-stephen")
      and hs.get_cutout("curry-stephen", sticker=True).media_type == "image/webp")
check("no cut-out, no sticker: the headshot", hs.get_cutout("curry-stephen-2", sticker=True).media_type == "image/jpeg")
check("and the headshot when there is none", hs.get_cutout("curry-stephen-2").media_type == "image/jpeg")
raises("and a 404 when there is neither", 404, lambda: hs.get_cutout("no-photo"))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: " + ", ".join(FAILS))
    sys.exit(1)
print("All headshot checks passed.")
