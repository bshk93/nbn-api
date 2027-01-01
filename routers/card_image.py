"""One trading card, front and back, as a PNG: what Discord's /card posts.

**Exact, not redrawn.** The picture is a screenshot of the site's own card,
from `nbn.today/cards/render/`, a bare page that draws one copy with the same
`cards/cards.js` and `css/cards.css` as `/cards/`. A PIL copy of the design
would drift the first time the card changed.

**The browser is the cost, so it runs as little as it can.**

* Each copy is drawn once and kept under `cards/images/<version>/`. The
  version is a hash of the three site files that draw a card, read from the
  live checkout, so a new card design draws everything again; the folder of
  the old design is deleted then, so only one set is ever kept.
* One screenshot at a time (`_render_lock`), under the same cap as `lowprio`:
  700 MB and 256 MB of swap at the lowest CPU and disk priority, so a browser
  that runs away is killed instead of the server. One measured at about
  600 MB across its processes (2027-01-01), almost all of it the browser
  starting, whatever the size of the picture.
* None at all while the box has under MIN_AVAILABLE_MB available (`Busy`).

The window is exactly the render page: SIZES must match its CSS.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode

from .constants import SITE_DIR, logger
from .cards import CARDS_DIR

RENDER_URL = "https://nbn.today/cards/render/"
IMAGES = CARDS_DIR / "images"
SIZES = {"card": (696, 480), "moment": (952, 352)}   # CSS px; the PNG is twice that
SCALE = 2
MIN_AVAILABLE_MB = 300
TIMEOUT = 60
LOCK_WAIT = 120
DESIGN_FILES = ("cards/cards.js", "css/cards.css", "cards/render/index.html")

_render_lock = threading.Lock()


class Busy(Exception):
    """The box is short of memory, or another card is taking too long."""


def _chrome() -> Optional[Path]:
    found = sorted(Path.home().glob(".cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"))
    return found[-1] if found else None


def available_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def design_version() -> str:
    h = hashlib.sha256()
    for name in DESIGN_FILES:
        try:
            h.update((SITE_DIR / name).read_bytes())
        except OSError:
            h.update(name.encode())
    return h.hexdigest()[:12]


def image_path(season: str, card: str, tier: str, serial: Optional[int], version: str) -> Path:
    name = f"{card}-{tier}" + (f"-{serial}" if tier != "base" else "")
    return IMAGES / version / season / f"{quote(name, safe='')}.png"


def _command(url: str, out: Path, size: tuple[int, int], chrome: Path) -> list[str]:
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect",
            "-p", "MemoryMax=700M", "-p", "MemorySwapMax=256M", "-p", "CPUWeight=10", "-p", "IOWeight=10",
            "nice", "-n", "19", "ionice", "-c", "3",
            str(chrome), "--no-sandbox", "--hide-scrollbars", "--force-prefers-reduced-motion",
            "--default-background-color=00000000", f"--window-size={size[0]},{size[1]}",
            f"--force-device-scale-factor={SCALE}", "--virtual-time-budget=10000", f"--screenshot={out}", url]


def _screenshot(url: str, out: Path, size: tuple[int, int]) -> None:
    chrome = _chrome()
    if not chrome:
        raise RuntimeError("No headless browser on this box")
    # systemd-run --user needs the user's bus, which a system service lacks.
    uid = os.getuid()
    env = {**os.environ, "XDG_RUNTIME_DIR": f"/run/user/{uid}",
           "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"}
    subprocess.run(_command(url, out, size, chrome), env=env, timeout=TIMEOUT, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def render(season: str, card: str, tier: str, serial: Optional[int] = None) -> bytes:
    """The PNG of one copy, drawn now if it hasn't been under this design."""
    version = design_version()
    path = image_path(season, card, tier, serial, version)
    if path.exists():
        return path.read_bytes()
    if not _render_lock.acquire(timeout=LOCK_WAIT):
        raise Busy("The card printer is backed up. Try again in a minute.")
    try:
        if path.exists():   # drawn while this one waited
            return path.read_bytes()
        if available_mb() < MIN_AVAILABLE_MB:
            raise Busy("The server is short on memory right now. Try again in a minute.")
        for old in IMAGES.glob("*"):
            if old.is_dir() and old.name != version:
                shutil.rmtree(old, ignore_errors=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        params = {"season": season, "card": card, "tier": tier, **({"serial": serial} if tier != "base" else {})}
        tmp = path.with_suffix(".tmp.png")
        _screenshot(f"{RENDER_URL}?{urlencode(params)}", tmp, SIZES["moment" if tier == "moment" else "card"])
        data = tmp.read_bytes()
        if len(data) < 1000:
            raise RuntimeError("The screenshot came back empty")
        tmp.replace(path)
        logger.info("cards: drew %s %s %s %s", season, card, tier, serial)
        return data
    finally:
        _render_lock.release()
