"""`routers/card_discord.py` and `routers/card_image.py` — Discord's /card. Pins:

  * autocomplete offers only the invoker's own copies, best first (Gold,
    Moment, Silver, Base), and nothing to someone who isn't linked
  * a picked copy must be in the binder; typed text shows the best match
  * the answer is an embed with the card as an attached PNG
  * a copy is drawn once per design and kept; a new design draws it again and
    drops the old folder
  * nothing is drawn while the box is short of memory, and that says so privately
  * the render page's window sizes match cards/render/index.html

Writes go to a temp directory; nothing here touches $DATA_DIR or runs a browser.

    venv/bin/python -m tests.test_card_discord
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import routers.cards as cards  # noqa: E402
import routers.card_image as card_image  # noqa: E402
import routers.card_discord as card_discord  # noqa: E402
import routers.discord as d  # noqa: E402
import routers.discord_commands as dc  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


TMP = Path(tempfile.mkdtemp(prefix="nbn-card-discord-test-"))
cards.CARDS_DIR = TMP / "cards"
(cards.CARDS_DIR / "members").mkdir(parents=True)
cards.finished_seasons = lambda: []
card_image.IMAGES = TMP / "images"
site = TMP / "site"
for name in card_image.DESIGN_FILES:
    (site / name).parent.mkdir(parents=True, exist_ok=True)
    (site / name).write_text("v1")
card_image.SITE_DIR = site

(cards.CARDS_DIR / "sets.json").write_text(json.dumps({
    "21-22": [["MIL", "smith-a", False], ["BOS", "jones-b", False], ["MIL", "jones-b", True]],
    "22-23": [["MIL", "smith-a", False]]}))
(cards.CARDS_DIR / "moments.json").write_text(json.dumps({"21-22": [{"id": "jones-50", "slug": "jones-b", "team": "BOS", "title": "50 in Game 7"}]}))
stamp = {"pack": "p", "by": "Alpha", "at": "2027-01-01T00:00:00+00:00"}
(cards.CARDS_DIR / "hits-21-22.json").write_text(json.dumps([
    {"card": "BOS:jones-b", "tier": "silver", "serial": 12, "owner": "Alpha", **stamp},
    {"card": "MIL:smith-a", "tier": "gold", "serial": 3, "owner": "Alpha", **stamp},
    {"card": "jones-50", "tier": "moment", "serial": 2, "owner": "Alpha", **stamp},
    {"card": "MIL:jones-b", "tier": "gold", "serial": 1, "owner": "Bravo", **stamp}]))
cards._save(cards._member_path("Alpha"), {"base": {"21-22": {"MIL:jones-b": 1, "BOS:jones-b": 2}, "22-23": {"MIL:smith-a": 1}}})
card_discord._names = lambda: {"smith-a": "Al Smith", "jones-b": "Bo Jones"}
d.member_by_discord_id = lambda did: {"1": "Alpha", "2": "Bravo"}.get(str(did))

drawn = []


def fake_shot(url, out, size):
    drawn.append((url, size))
    out.write_bytes(b"\x89PNG" + b"x" * 2000)


card_image._screenshot = fake_shot
card_image.available_mb = lambda: 900
ALPHA, STRANGER = {"id": "1"}, {"id": "9"}


def ac(value, invoker):
    return dc.autocomplete({"name": "card", "options": [{"name": "card", "value": value, "focused": True}]}, invoker)


def run(value, invoker):
    return dc.dispatch({"name": "card", "options": [{"name": "card", "value": value}]}, invoker)


print("autocomplete")
mine = ac("", ALPHA)
check("only your own copies, best first", [m["value"] for m in mine] == [
    "21-22|MIL:smith-a|gold|3", "21-22|jones-50|moment|2", "21-22|BOS:jones-b|silver|12",
    "22-23|MIL:smith-a|base|", "21-22|BOS:jones-b|base|", "21-22|MIL:jones-b|base|"])
check("labels say who, which and what copy", mine[0]["name"] == "Al Smith · MIL 2021-22 · Gold 3/10"
      and mine[1]["name"] == "Bo Jones · 50 in Game 7 · Moment 2/10" and mine[5]["name"].endswith("MIL 2021-22 Traded · Base"))
check("typing narrows it", {m["value"] for m in ac("smith", ALPHA)} == {"21-22|MIL:smith-a|gold|3", "22-23|MIL:smith-a|base|"})
check("someone unlinked gets nothing", ac("", STRANGER) == [])

print("showing a card")
r = run("21-22|MIL:smith-a|gold|3", ALPHA)
e = r["data"]["embeds"][0]
check("an embed with the card attached", r["_files"][0][0] == "card.png" and e["image"]["url"] == "attachment://card.png"
      and e["title"] == "Gold Al Smith, 3 of 10" and "**Alpha**" in e["description"] and not r["data"].get("flags"))
check("it links to the card's page", "tab=card" in e["url"] and "season=21-22" in e["url"] and "member=Alpha" in e["url"])
check("the render page is asked for exactly that copy, at card size", len(drawn) == 1
      and drawn[0][0] == card_image.RENDER_URL + "?season=21-22&card=MIL%3Asmith-a&tier=gold&serial=3" and drawn[0][1] == card_image.SIZES["card"])
run("21-22|MIL:smith-a|gold|3", ALPHA)
check("a second showing uses the kept picture", len(drawn) == 1)
run("jones", ALPHA)
check("typed text shows the best copy that matches, a moment at moment size", drawn[-1][1] == card_image.SIZES["moment"] and "tier=moment" in drawn[-1][0])
run("22-23|MIL:smith-a|base|", ALPHA)
check("a Base has no serial", drawn[-1][0].endswith("tier=base"))
check("someone else's copy is refused, privately", run("21-22|MIL:jones-b|gold|1", ALPHA)["data"]["flags"] == d.EPHEMERAL)
check("no match is refused", run("nobody", ALPHA)["data"]["flags"] == d.EPHEMERAL)
check("unlinked is told to link", "link" in run("smith", STRANGER)["data"]["content"].lower())

print("the design changes")
old = card_image.design_version()
(site / "css/cards.css").write_text("v2")
n = len(drawn)
run("21-22|MIL:smith-a|gold|3", ALPHA)
check("a new design draws it again", len(drawn) == n + 1)
check("and only one design's pictures are kept", not (card_image.IMAGES / old).exists())

print("short of memory")
card_image.available_mb = lambda: 100
n = len(drawn)
r = run("21-22|BOS:jones-b|silver|12", ALPHA)
check("nothing is drawn, and it says so privately", len(drawn) == n and r["data"]["flags"] == d.EPHEMERAL and "memory" in r["data"]["content"])
card_image.available_mb = lambda: 900

print("the site's render page")
page = next((p for p in (ROOT.parent / "nbn-today-dev/cards/render/index.html", ROOT.parent / "nbn-today/cards/render/index.html") if p.exists()), None)
if page:
    src = page.read_text()
    w, h = 320, 448   # a 20rem card
    pad, gap = 16, 24
    check("the render page draws a 20rem card with the padding SIZES assumes",
          "--card-w: 20rem" in src and f"gap: {gap}px" in src and f"padding: {pad}px" in src
          and card_image.SIZES["card"] == (2 * w + gap + 2 * pad, h + 2 * pad)
          and card_image.SIZES["moment"] == (2 * h + gap + 2 * pad, w + 2 * pad))
else:
    print("  [skip] no cards/render/index.html beside this checkout")

print("the command is registered")
defs = {x["name"]: x for x in dc.discord_definitions()}
check("/card has one required, autocompleted option", defs["card"]["options"][0]["autocomplete"] and defs["card"]["options"][0]["required"]
      and "auto" not in defs["card"]["options"][0])

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("CARD DISCORD TESTS PASS")
