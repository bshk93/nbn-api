"""An uploaded picture is measured before it is decoded.

    venv/bin/python -m tests.test_uploads
"""
import io
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import tweet_images, tweets, uploads  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def pic(w, h, fmt, mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, (w, h)).save(buf, fmt)
    return buf.getvalue()


def refused(fn, exc):
    try:
        fn()
    except exc:
        return True
    return False


bomb = pic(6000, 6000, "PNG", "1")
check("the test file is small", len(bomb) < 100_000)
check("a small file with too many pixels is refused",
      refused(lambda: uploads.open_image(bomb, 400), uploads.TooManyPixels))
check("the tweet photo says so", refused(lambda: tweet_images.save_photo(bomb), tweet_images.ImageError))
check("the tweet avatar too", refused(lambda: tweets._square(bomb), uploads.TooManyPixels))
img = uploads.open_image(pic(4000, 3000, "JPEG"), 400)
check("a phone JPEG opens, already reduced", 400 <= min(img.size) < 3000)
check("a normal PNG opens at full size", uploads.open_image(pic(800, 600, "PNG"), 400).size == (800, 600))
check("a wide avatar still comes out square", tweets._square(pic(3000, 1000, "JPEG")).size[0]
      == tweets._square(pic(3000, 1000, "JPEG")).size[1] == tweets.AVATAR_PX)

if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all checks passed")
