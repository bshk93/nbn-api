"""Tests for the mock-draft article type (routers/news_mock.py and its wiring in
routers/news.py). Written 2026-12-31 alongside the feature.

What this pins:

  * **The editor's row order is the draft order.** Picks are renumbered 1..N
    as sent, so moving a row can never leave two picks with one number.
  * **Teams are checked, prospects are not.** A mock names real NBA prospects
    the site has no bio for yet, so a prospect is free text; a team that isn't
    one of the 30 is a typo and is refused.
  * **The board is the article.** No intro is fine, an empty board is not, on
    both submit and publish. A plain article still needs a body.
  * **Only a mock takes a board.** PATCHing `mock` onto a plain article is a 422.

    venv/bin/python -m tests.test_news_mock
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
import routers.news as news  # noqa: E402
import routers.news_mock as md  # noqa: E402

STORE = []
news.load_articles = lambda: STORE
def _load_one(article_id):
    return next((a for a in STORE if a.get("id") == article_id), None)
news._load_article = _load_one
def _save_one(a):
    idx = next((i for i, x in enumerate(STORE) if x.get("id") == a["id"]), None)
    if idx is None:
        STORE.append(a)
    else:
        STORE[idx] = a
news._save_article = _save_one
news.log_write = lambda info, msg: None
news.load_members = lambda: {"alice": {}}
news._announce_published = lambda a: None
news._notify_published = lambda a, by: None

ALICE = {"name": "alice", "roles": []}

FAILS = []
def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond: FAILS.append(name)

def raises(name, fn, exc=ValueError, status=None):
    try:
        fn()
    except exc as e:
        ok = status is None or getattr(e, "status_code", None) == status
        check(name, ok)
        if not ok: print("      got:", e.status_code, e.detail)
        return
    check(name, False)

# ── clean ────────────────────────────────────────────────────────────────────
print("clean")
board = md.clean({"year": "2027", "picks": [
    {"pick": 7, "round": 1, "team": "cha", "orig": "CHA", "prospect": " AJ Dybantsa ", "pos": "SF",
     "school": "BYU", "note": "Day-one wing."},
    {"pick": 7, "round": "2", "team": "", "prospect": ""},
]})
check("year is an int", board["year"] == 2027)
check("picks renumber in the order sent", [p["pick"] for p in board["picks"]] == [1, 2])
check("teams upper-case", board["picks"][0]["team"] == "CHA")
check("text is trimmed", board["picks"][0]["prospect"] == "AJ Dybantsa")
check("round kept as sent", board["picks"][1]["round"] == 2)
check("an open slot is allowed", board["picks"][1]["team"] == "" and board["picks"][1]["prospect"] == "")
check("no stray keys survive", set(board["picks"][0]) == {"pick", "round", "team", "orig", "prospect",
                                                         "pos", "school", "note", "slug"})
check("a profile slug is kept", md.clean({"picks": [{"slug": "dybantsa-aj"}]})["picks"][0]["slug"] == "dybantsa-aj")
raises("a malformed slug", lambda: md.clean({"picks": [{"slug": "../etc"}]}))
raises("an unknown team", lambda: md.clean({"picks": [{"team": "XYZ"}]}))
raises("round 3", lambda: md.clean({"picks": [{"round": 3}]}))
raises("too many picks", lambda: md.clean({"picks": [{}] * (md.MAX_PICKS + 1)}))
raises("an overlong note", lambda: md.clean({"picks": [{"note": "x" * 2001}]}))
raises("a silly year", lambda: md.clean({"year": 1999, "picks": []}))
raises("picks not a list", lambda: md.clean({"picks": "nope"}))

TEAMS30 = sorted(md.VALID_TEAMS)
kept = md.clean({"picks": [], "basis": {"as_of": "2026-12-31", "order": TEAMS30, "owners": {"1-ATL": "UTA", "2-BOS": ""}}})
check("the loaded order is kept", kept["basis"]["order"] == TEAMS30 and kept["basis"]["owners"]["1-ATL"] == "UTA")
check("no basis, no key", "basis" not in md.clean({"picks": []}))
raises("a basis missing a team", lambda: md.clean({"picks": [], "basis": {"as_of": "2026-12-31", "order": TEAMS30[:-1]}}))
raises("a basis with a bad owner key", lambda: md.clean(
    {"picks": [], "basis": {"as_of": "2026-12-31", "order": TEAMS30, "owners": {"3-ATL": "UTA"}}}))
raises("a basis with a bad date", lambda: md.clean({"picks": [], "basis": {"as_of": "soon", "order": TEAMS30}}))

check("teaser reads the filled picks only",
      md.teaser({"mock": board}) == "1. CHA AJ Dybantsa")

# ── routes ───────────────────────────────────────────────────────────────────
print("\nroutes")
a = news.create_article(news.ArticleCreate(title="Mock 1.0", type="mock_draft", year=2027), ALICE)
aid = a["id"]
check("created as a mock draft", a["type"] == "mock_draft" and a["mock"] == {"year": 2027, "picks": []})
raises("a bad year at create", lambda: news.create_article(
    news.ArticleCreate(title="x", type="mock_draft", year=1800), ALICE), HTTPException, 422)

raises("publishing an empty board", lambda: news.publish_article(aid, news.PublishIn(), ALICE),
       HTTPException, 422)
raises("submitting an empty board", lambda: news.submit_article(aid, ALICE), HTTPException, 422)

news.patch_article(aid, news.ArticlePatch(mock={"year": 2027, "picks": [
    {"round": 1, "team": "WAS", "orig": "WAS", "prospect": "Darryn Peterson"}]}), ALICE)
check("the board saves", news._load_article(aid)["mock"]["picks"][0]["prospect"] == "Darryn Peterson")
raises("a bad board on patch", lambda: news.patch_article(
    aid, news.ArticlePatch(mock={"picks": [{"team": "NOPE"}]}), ALICE), HTTPException, 422)

out = news.publish_article(aid, news.PublishIn(), ALICE)
check("publishes with no intro once a prospect is named", out["status"] == "published")
check("the teaser is the board", news._article_teaser(out) == "1. WAS Darryn Peterson")

card = next(x for x in news.list_news(None)["articles"] if x["id"] == aid)
check("a list card carries the top of the board without write-ups",
      card["mock"]["picks"][0]["prospect"] == "Darryn Peterson" and "note" not in card["mock"]["picks"][0])

plain = news.create_article(news.ArticleCreate(title="Plain"), ALICE)
raises("a board on a plain article", lambda: news.patch_article(
    plain["id"], news.ArticlePatch(mock={"picks": []}), ALICE), HTTPException, 422)
raises("a plain article still needs a body", lambda: news.publish_article(
    plain["id"], news.PublishIn(), ALICE), HTTPException, 422)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all checks passed")
