"""NBN Twitter — made-up posts reacting to each game day, for flavor.

A cast of fictional accounts (a stats account, an insider, beat writers, fan
accounts, the players themselves) reacting to what really happened that day.
They are written at the end of the daily box score run
(nbn-today/.claude/commands/parse-boxscores.md § 8), from the committed box
scores and the lore, and shown on the homepage card.

The text is fiction; the numbers in it are not. Nothing here checks that,
because it can't: the skill checks every number against the box score before
posting. What this module does guard is the shape: a tweet fits in 280
characters, a handle is a handle, and `teams` names real teams so the card can
link a tweet to its game.

Stored as {"seq": int, "items": [...]} like quadrants.json, so a tweet's
number stays its own after older ones are deleted.

    GET    /api/tweets             public, newest first (?limit=, ?before=, ?team=, ?handle=a,b)
    POST   /api/tweets             stats or rosters — one game day's batch
    DELETE /api/tweets/{n}         stats or rosters, or the member who posted it

Members post too, one tweet at a time, as themselves or under an identity they
make up (a scoop account). An identity can be saved as a profile and picked
again later:

    POST   /api/tweets/member          member — {text, identity, profile_id?, handle?, name?, team?, save?}
    GET    /api/tweets/profiles        member — my own handle and my saved profiles
    POST   /api/tweets/profiles        member — save one {handle, name, team?}
    DELETE /api/tweets/profiles/{n}    the member who saved it, or admin
    PUT    /api/tweets/profiles/{n}/avatar   the member who saved it — a picture (multipart `file`)
    DELETE /api/tweets/profiles/{n}/avatar   the member who saved it, or admin
    GET    /api/tweets/avatars/{key}.jpg     public — a saved profile's picture
    GET    /api/tweets/{n}/poster      admin — who really posted a member tweet
    POST   /api/tweets/rumor           member — {text}: leak a rumor to @NBNRumorMill (NB¥200)
    POST   /api/tweets/images          member — upload a photo for a tweet (multipart `file`)
    GET    /api/tweets/images/{name}   public — a tweet's picture

A tweet can carry one picture (`image`, served as `image_url`): a card drawn
from the API's data or a box score screenshot for the box score run's tweets
(`card` / `media` on the batch), or a member's uploaded photo. How each is
made is in routers/tweet_images.py. The picture is deleted with its tweet, and
shows in the Discord post as the embed's image.

Who really posted is stored on every member tweet (`poster`) and never leaves
the API except through that admin route; the public list drops it. A handle
belongs to whoever used it first (`_handle_owner`): the official cast, a
member's own handle, a saved profile, or a past tweet. Nobody else can post
under it, so a scoop account can't be impersonated and nobody can post as
@NBNStatMuse.

A saved profile can carry a picture, cropped square and stored in
TWEET_AVATARS_DIR under a random key. The key changes on every upload, so the
URL can be cached for good, and it says nothing about who owns the profile.
A tweet takes its profile's current picture when listed (`_avatars`), so a new
picture shows on old tweets too, and a forgotten profile's tweets go back to
the logo or initial.

A tweet can answer another one. `reply_to` makes it a reply and `quote_of` a
quote tweet; each names a stored tweet's number, or in a batch an earlier
tweet of the same batch as "t<n>" (its 1-based place), which the post turns
into the real number. The list sends `reply_to_handle` and `quoted` (the
quoted tweet's name, handle and text, or null once it is deleted) so the card
needs no second fetch. `note` is a Community Note under the tweet, written by
the batch only (members can't fact-check each other with it).

Other routers post through `post_one` for real events that happen off the box
score: arena naming rights (routers/arenas.py) post one when a bid lands. Those
carry a `ref` naming the event, so `delete_by_ref` can take the tweet down if
the event is undone.

A member can also pay to leak a rumor (`POST /api/tweets/rumor`). It goes out
under the official @NBNRumorMill, never the member's own handle, with their
words quoted inside a template picked at random: a made-up source ("a rival
GM") and a frame ("Per {source}: "...""). Every frame works with any quote, so
the member only writes what they're hearing. Who leaked it is kept as `poster`
like any member tweet, and the NB¥ charge is kept off the public ledger
(routers/nbyen.py `_HIDDEN_KINDS`), since its timestamp would name them.

Every stored tweet is also posted to `DISCORD_TWEETS_CHANNEL`, one message
each, as an embed that reads like the card (`_embed`). Inert without the
channel. Deleting a tweet here does not take its Discord post down: the shared
transport doesn't keep message ids.

Pinned by tests/test_tweets.py.
"""
from __future__ import annotations

import io
import logging
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from . import discord_transport as transport
from . import tweet_images
from .auth import _resolve_token, get_token_info, has_role, load_members, require_admin, require_any_role
from .constants import TWEET_AVATARS_DIR, TWEET_PROFILES_FILE, TWEET_UPLOADS_FILE, TWEETS_FILE
from .league_time import league_today_str
from .storage import _load_json, _save_json, log_write
from .constants import VALID_TEAMS
from typing import TYPE_CHECKING
if TYPE_CHECKING:  # Pillow loads lazily, only when a picture is cropped
    from PIL import Image

router = APIRouter()
logger = logging.getLogger(__name__)

DISCORD_TWEETS_CHANNEL = os.environ.get("DISCORD_TWEETS_CHANNEL", "").strip()
SITE = "https://nbn.today"
# A game day is at most one batch of MAX_BATCH, plus the odd arena tweet.
MAX_BURST = 30
BURST_WINDOW = 900   # seconds

_tweets_lock = threading.Lock()

TEAMS = VALID_TEAMS
HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_BATCH = 20
MAX_BATCH_IMAGES = 4   # a picture on every tweet is noise, and each one is drawn on the box
MAX_LIMIT = 100
REF_RE = re.compile(r"^t\d{1,2}$")


def _upper_team(v):
    if v is None:
        return v
    v = v.upper()
    if v not in TEAMS:
        raise ValueError(f"unknown team {v!r}")
    return v


class CardSpec(BaseModel):
    """A card drawn from the API's data (tweet_images.py): `ticker` charts a
    team's price, `statline` shows a player's line in the tweet's game, and
    `chart` draws a named series in a shape (tweet_charts.py: `series`,
    `shape`, and the series' own arguments)."""
    kind: str = Field(..., pattern="^(ticker|statline|chart)$")
    team: Optional[str] = None
    slug: Optional[str] = Field(None, max_length=80)
    days: int = Field(14, ge=5, le=60)
    series: Optional[str] = Field(None, max_length=40)
    shape: Optional[str] = Field(None, pattern="^(line|columns|hbar|donut|compare)$")
    stat: Optional[str] = Field(None, max_length=12)
    last: int = Field(10, ge=3, le=60)
    n: int = Field(5, ge=3, le=10)
    award: Optional[str] = Field(None, max_length=8)
    slugs: list[str] = Field(default_factory=list, max_length=2)
    scope: Optional[str] = Field(None, pattern="^(game|season)$")

    @model_validator(mode="after")
    def _chart_named(self):
        if self.kind == "chart" and not (self.series and self.shape):
            raise ValueError("a chart needs `series` and `shape`")
        return self

    _team = field_validator("team")(_upper_team)


class MediaSpec(BaseModel):
    """A real picture: one team's box score screenshot of the tweet's game, or
    a player's headshot."""
    kind: str = Field(..., pattern="^(boxscore|headshot)$")
    team: Optional[str] = None
    slug: Optional[str] = Field(None, max_length=80)

    _team = field_validator("team")(_upper_team)


class TweetIn(BaseModel):
    handle: str
    name: str = Field(..., min_length=1, max_length=50)
    text: str = Field(..., min_length=1, max_length=280)
    # The game it is about, as [away, home]; empty for a tweet about the day.
    teams: list[str] = Field(default_factory=list, max_length=2)
    # Set when the account is the player himself, so the card shows his face.
    slug: Optional[str] = Field(None, max_length=80)
    # The fan account's team, for its colour. Optional for everyone else.
    team: Optional[str] = None
    likes: int = Field(0, ge=0, le=10_000_000)
    retweets: int = Field(0, ge=0, le=10_000_000)
    # At most one picture: a drawn card or a real one. Neither is stored; the
    # file made from it is, as `image`.
    card: Optional[CardSpec] = None
    media: Optional[MediaSpec] = None
    # Another tweet this one answers or quotes: a stored number, or "t<n>"
    # for an earlier tweet in the same batch. A Community Note under it.
    reply_to: Optional[int | str] = None
    quote_of: Optional[int | str] = None
    note: Optional[str] = Field(None, min_length=1, max_length=280)

    @field_validator("reply_to", "quote_of")
    @classmethod
    def _ref(cls, v):
        if v is None or (isinstance(v, int) and v > 0) or (isinstance(v, str) and REF_RE.match(v)):
            return v
        raise ValueError('a tweet number, or "t<n>" for an earlier tweet in this batch')

    @model_validator(mode="after")
    def _one_picture(self):
        if self.card and self.media:
            raise ValueError("a tweet has one picture: `card` or `media`, not both")
        return self

    @field_validator("handle")
    @classmethod
    def _handle(cls, v):
        v = v.lstrip("@")
        if not HANDLE_RE.match(v):
            raise ValueError("handle is 1-15 letters, digits or underscores")
        return v

    @field_validator("teams")
    @classmethod
    def _teams(cls, v):
        v = [t.upper() for t in v]
        if any(t not in TEAMS for t in v):
            raise ValueError(f"unknown team in {v}")
        if len(v) == 1:
            raise ValueError("teams is [away, home], or empty")
        return v

    @field_validator("team")
    @classmethod
    def _team(cls, v):
        if v is None:
            return v
        v = v.upper()
        if v not in TEAMS:
            raise ValueError(f"unknown team {v!r}")
        return v


class TweetBatch(BaseModel):
    date: str  # the game day the batch is about
    tweets: list[TweetIn] = Field(..., min_length=1, max_length=MAX_BATCH)

    @field_validator("date")
    @classmethod
    def _date(cls, v):
        if not DATE_RE.match(v):
            raise ValueError("date is YYYY-MM-DD")
        return v

    @model_validator(mode="after")
    def _few_pictures(self):
        n = sum(1 for t in self.tweets if t.card or t.media)
        if n > MAX_BATCH_IMAGES:
            raise ValueError(f"{n} pictures in one batch; at most {MAX_BATCH_IMAGES}")
        return self

    @model_validator(mode="after")
    def _refs_earlier(self):
        for i, t in enumerate(self.tweets, 1):
            for v in (t.reply_to, t.quote_of):
                if isinstance(v, str) and not 1 <= int(v[1:]) < i:
                    raise ValueError(f"tweet {i}: {v} is not an earlier tweet in this batch")
        return self


def _load_store() -> dict:
    return _load_json(TWEETS_FILE, {"seq": 0, "items": []})


def _save_store(store: dict):
    _save_json(TWEETS_FILE, store)


def _embed(item: dict) -> dict:
    """One tweet as a Discord embed: the account as the author line, the text
    as the body, likes and retweets in the footer, the team's colour."""
    from .discord import TEAM_COLORS, NBN_BLUE   # lazy: discord.py is a heavy import
    teams = item.get("teams") or []
    colour_team = item.get("team") or (teams[1] if teams else None)
    author = {"name": f"{item['name']} (@{item['handle']})"}
    if item.get("avatar"):
        author["icon_url"] = SITE + item["avatar"]
    elif item.get("slug"):
        author["icon_url"] = f"{SITE}/api/players/{item['slug']}/headshot"
    text = item["text"]
    if item.get("reply_to_handle"):
        text = f"*Replying to @{item['reply_to_handle']}*\n{text}"
    q = item.get("quoted")
    if q:
        text += "\n\n" + "\n".join("> " + ln for ln in f"**{q['name']}** @{q['handle']}\n{q['text']}".splitlines())
    if item.get("note"):
        text += f"\n\n\U0001F465 **Readers added context:** {item['note']}"
    embed = {
        "author": author,
        "description": text[:4000],
        "color": TEAM_COLORS.get(colour_team, NBN_BLUE),
        "footer": {"text": (f"\u2764 {item['likes']:,}   \U0001F501 {item['retweets']:,}   \u00b7 NBN Twitter"
                            if item.get("likes") or item.get("retweets") else "NBN Twitter")},
        "timestamp": item["created_at"],
    }
    if len(teams) == 2:
        embed["footer"]["text"] += f" \u00b7 {teams[0]} @ {teams[1]}"
    if item.get("image"):
        embed["image"] = {"url": SITE + tweet_images.url_of(item["image"])}
    return embed


def _notify(items: list[dict]) -> None:
    """Post each tweet to Discord. Never raises; the tweets are already saved."""
    try:
        if not transport.configured(DISCORD_TWEETS_CHANNEL):
            return
        for item in items:
            transport.send(DISCORD_TWEETS_CHANNEL,
                           lambda item=item: {"embeds": [_embed(item)],
                                              "allowed_mentions": {"parse": []}},
                           max_burst=MAX_BURST, burst_window=BURST_WINDOW)
    except Exception as exc:
        logger.warning("Tweet notify failed: %s", exc)


def post_one(tweet: TweetIn, date: str, author: str, ref: str) -> dict:
    """Store one tweet written by the API itself, tagged with the event it is about."""
    now = datetime.now(timezone.utc).isoformat()
    with _tweets_lock:
        store = _load_store()
        store["seq"] += 1
        item = {"id": store["seq"], "date": date, "created_at": now,
                "author": author, "ref": ref, **tweet.model_dump()}
        store["items"].append(item)
        _save_store(store)
    _notify([item])
    return item


def delete_by_ref(ref: str) -> int:
    """Remove every tweet tagged `ref`; returns how many went."""
    with _tweets_lock:
        store = _load_store()
        keep = [t for t in store["items"] if t.get("ref") != ref]
        gone = len(store["items"]) - len(keep)
        for t in store["items"]:
            if t.get("ref") == ref:
                tweet_images.drop(t.get("image"))
        if gone:
            store["items"] = keep
            _save_store(store)
    return gone


# Fields that never leave the API on the public list: who really posted, and
# which member account an official batch came in on.
_PRIVATE = ("poster", "author", "profile_id")


def _avatars() -> dict[int, str]:
    """Saved profile id -> its picture's URL, for the profiles that have one."""
    return {p["id"]: _avatar_url(p["avatar"]) for p in _load_profiles()["items"] if p.get("avatar")}


def _public(item: dict, me: Optional[str], avatars: Optional[dict] = None,
            by_id: Optional[dict] = None) -> dict:
    out = {k: v for k, v in item.items() if k not in _PRIVATE}
    by_id = by_id or {}
    if item.get("reply_to"):
        parent = by_id.get(item["reply_to"])
        out["reply_to_handle"] = parent["handle"] if parent else None
    if item.get("quote_of"):
        q = by_id.get(item["quote_of"])
        out["quoted"] = ({k: q.get(k) for k in ("id", "handle", "name", "text", "date", "slug", "team")}
                         if q else None)
    if item.get("image"):
        out["image_url"] = tweet_images.url_of(item["image"])
    if avatars and item.get("profile_id") in avatars:
        out["avatar"] = avatars[item["profile_id"]]
    if me and item.get("poster") == me:
        out["mine"] = True
    return out


@router.get("/api/tweets")
def list_tweets(limit: int = Query(20, ge=1, le=MAX_LIMIT),
                before: Optional[int] = None,
                team: Optional[str] = None,
                handle: Optional[str] = None,
                authorization: Optional[str] = Header(None)):
    items = all_items = _load_store()["items"]
    if before is not None:
        items = [t for t in items if t["id"] < before]
    if team:
        team = team.upper()
        items = [t for t in items if team in t["teams"] or t.get("team") == team]
    if handle:
        # ?handle=GaryOnTheBeat,TripPenimore — one account's own history.
        want = {h.strip().lstrip("@").lower() for h in handle.split(",") if h.strip()}
        items = [t for t in items if t["handle"].lower() in want]
    items = sorted(items, key=lambda t: t["id"], reverse=True)
    # Signed in, your own member tweets come back marked `mine`, so the card
    # can offer to delete them. Never an error: the list is public.
    me = None
    if authorization and authorization.startswith("Bearer "):
        me = (_resolve_token(authorization) or {}).get("name")
    avatars = _avatars()
    by_id = {t["id"]: t for t in all_items}
    return [_public(t, me, avatars, by_id) for t in items[:limit]]


class ChartCheckBody(BaseModel):
    date: str
    tweets: list[TweetIn] = Field(..., min_length=1, max_length=MAX_BATCH)


@router.post("/api/tweets/charts/check")
def check_charts(body: ChartCheckBody):
    """Resolve every `chart` card in a batch without drawing or storing it:
    what the POST would refuse the batch over, for build/check_tweets.py.
    Public, like the /api/validate endpoints: it reads, never writes."""
    from . import tweet_charts
    if not DATE_RE.match(body.date):
        raise HTTPException(status_code=422, detail="date is YYYY-MM-DD")
    cache, out = {}, []
    for i, t in enumerate(body.tweets, 1):
        if not (t.card and t.card.kind == "chart"):
            continue
        try:
            data = tweet_images.chart_data(t, body.date, cache)
            out.append({"tweet": i, "ok": True, "title": data["title"], "subtitle": data["subtitle"]})
        except tweet_images.ImageError as exc:
            out.append({"tweet": i, "ok": False, "error": str(exc)})
    return {"charts": out, "series": {k: v[1] for k, v in tweet_charts.SERIES.items()}}


@router.post("/api/tweets")
def post_tweets(body: TweetBatch, info: dict = Depends(require_any_role("stats", "rosters"))):
    now = datetime.now(timezone.utc).isoformat()
    # Pictures first, outside the lock: a card that can't be drawn refuses the
    # whole batch (fix that tweet and post again) and leaves nothing behind.
    images, cache = [], {}
    try:
        for i, t in enumerate(body.tweets, 1):
            try:
                images.append(tweet_images.for_tweet(t, body.date, cache))
            except tweet_images.ImageError as exc:
                raise HTTPException(status_code=422, detail=f"tweet {i} (@{t.handle}): {exc}")
    except Exception:
        for name in images:
            tweet_images.drop(name)
        raise
    with _tweets_lock:
        store = _load_store()
        known = {t["id"] for t in store["items"]}
        out = []
        for i, (t, image) in enumerate(zip(body.tweets, images), 1):
            store["seq"] += 1
            item = {"id": store["seq"], "date": body.date, "created_at": now,
                    "author": info["name"], **t.model_dump(exclude={"card", "media"})}
            for k in ("reply_to", "quote_of"):
                v = item[k]
                if isinstance(v, str):
                    item[k] = out[int(v[1:]) - 1]["id"]
                elif v is not None and v not in known:
                    for name in images:
                        tweet_images.drop(name)
                    raise HTTPException(status_code=422, detail=f"tweet {i}: no tweet #{v} to {k.replace('_', ' ')}")
            if image:
                item["image"] = image
            out.append(item)
        store["items"].extend(out)
        _save_store(store)
        by_id = {t["id"]: t for t in store["items"]}
    _notify([_public(t, None, None, by_id) for t in out])
    log_write(info, f"POST tweets — {len(out)} for {body.date}")
    return out


@router.delete("/api/tweets/{tweet_id}")
def delete_tweet(tweet_id: int, info: dict = Depends(get_token_info)):
    with _tweets_lock:
        store = _load_store()
        idx = next((i for i, t in enumerate(store["items"]) if t["id"] == tweet_id), None)
        if idx is None:
            raise HTTPException(status_code=404, detail="Tweet not found")
        mine = store["items"][idx].get("poster") == info["name"]
        if not mine and not any(has_role(info, r) for r in ("stats", "rosters", "admin")):
            raise HTTPException(status_code=403, detail="Only the poster, stats or rosters can delete a tweet")
        gone = store["items"].pop(idx)
        _save_store(store)
    tweet_images.drop(gone.get("image"))
    log_write(info, f"DELETE tweets/{tweet_id}")
    return {"ok": True}


# ── Member tweets ─────────────────────────────────────────────────────────────

MEMBER_DAILY_LIMIT = 10     # tweets per member per rolling 24 hours
MAX_PROFILES = 10           # saved identities per member
AVATAR_MAX_BYTES = 8 * 1024 * 1024   # a phone photo; it is shrunk on the way in
AVATAR_PX = 128             # shown at 36px, so this covers a 3x screen
AVATAR_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
AVATAR_KEY_RE = re.compile(r"^[0-9a-f]{16}$")


def _load_profiles() -> dict:
    return _load_json(TWEET_PROFILES_FILE, {"seq": 0, "items": []})


def _save_profiles(store: dict):
    _save_json(TWEET_PROFILES_FILE, store)


def _avatar_url(key: str) -> str:
    return f"/api/tweets/avatars/{key}.jpg"


def _drop_avatar_file(key: Optional[str]):
    if key and AVATAR_KEY_RE.match(key):
        (TWEET_AVATARS_DIR / f"{key}.jpg").unlink(missing_ok=True)


def _profile_out(p: dict) -> dict:
    out = {k: p[k] for k in ("id", "handle", "name", "team")}
    out["avatar"] = _avatar_url(p["avatar"]) if p.get("avatar") else None
    return out


def _self_handle(member: str) -> str:
    """A member's own handle: their name with anything Twitter wouldn't allow
    taken out, cut to 15."""
    return (re.sub(r"[^A-Za-z0-9_]", "", member) or "member")[:15]


def _handle_owner(handle: str, tweets: list[dict], profiles: list[dict]) -> Optional[str]:
    """Who a handle belongs to, case-insensitively: a member's name, or
    "official" for the cast the box score run and the API post as. None when
    it is free."""
    h = handle.lower()
    if h in RESERVED_HANDLES:
        return "official"
    for name in load_members():
        if _self_handle(name).lower() == h:
            return name
    for p in profiles:
        if p["handle"].lower() == h:
            return p["owner"]
    for t in sorted(tweets, key=lambda t: t["id"]):
        if t["handle"].lower() == h:
            return t.get("poster") or "official"
    return None


def _member_team(name: str) -> Optional[str]:
    from .proposals import _member_current_team   # lazy, like the colours
    team = _member_current_team(name)
    return team.upper() if team and team.upper() in TEAMS else None


class Identity(BaseModel):
    handle: str
    name: str = Field(..., min_length=1, max_length=50)
    team: Optional[str] = None

    _handle = field_validator("handle")(TweetIn._handle.__func__)
    _team = field_validator("team")(TweetIn._team.__func__)


class MemberTweet(BaseModel):
    text: str = Field(..., min_length=1, max_length=280)
    # "self" posts as you; "profile" as one of your saved identities; "anon"
    # as a made-up one given here, saved as a profile too when `save` is set.
    identity: str = Field("self", pattern="^(self|profile|anon)$")
    profile_id: Optional[int] = None
    handle: Optional[str] = None
    name: Optional[str] = Field(None, max_length=50)
    team: Optional[str] = None
    save: bool = False
    # A photo this member uploaded with POST /api/tweets/images.
    image: Optional[str] = None
    reply_to: Optional[int] = Field(None, gt=0)
    quote_of: Optional[int] = Field(None, gt=0)


def _claim(handle: str, member: str, tweets: list[dict], profiles: list[dict]):
    owner = _handle_owner(handle, tweets, profiles)
    if owner and owner != member:
        raise HTTPException(status_code=409, detail=f"@{handle} is already taken")


@router.get("/api/tweets/profiles")
def my_profiles(info: dict = Depends(get_token_info)):
    me = info["name"]
    return {
        "self": {"handle": _self_handle(me), "name": me, "team": _member_team(me)},
        "profiles": [_profile_out(p) for p in _load_profiles()["items"] if p["owner"] == me],
    }


def _add_profile(ident: Identity, me: str, tweets: list[dict], profiles: dict) -> dict:
    """Save one identity into `profiles` (the caller saves the file)."""
    if sum(p["owner"] == me for p in profiles["items"]) >= MAX_PROFILES:
        raise HTTPException(status_code=400, detail=f"You can save up to {MAX_PROFILES} identities")
    _claim(ident.handle, me, tweets, profiles["items"])
    if any(p["owner"] == me and p["handle"].lower() == ident.handle.lower() for p in profiles["items"]):
        raise HTTPException(status_code=409, detail=f"You already saved @{ident.handle}")
    profiles["seq"] += 1
    p = {"id": profiles["seq"], "owner": me, "created_at": datetime.now(timezone.utc).isoformat(),
         **ident.model_dump()}
    profiles["items"].append(p)
    return p


@router.post("/api/tweets/profiles")
def save_profile(body: Identity, info: dict = Depends(get_token_info)):
    with _tweets_lock:
        profiles = _load_profiles()
        p = _add_profile(body, info["name"], _load_store()["items"], profiles)
        _save_profiles(profiles)
    log_write(info, f"POST tweets/profiles — @{p['handle']}")
    return _profile_out(p)


@router.delete("/api/tweets/profiles/{profile_id}")
def delete_profile(profile_id: int, info: dict = Depends(get_token_info)):
    """Forget a saved identity. Its handle stays taken by any tweets already
    posted under it, so nobody else can pick it up and pass as you."""
    with _tweets_lock:
        profiles = _load_profiles()
        idx = next((i for i, p in enumerate(profiles["items"]) if p["id"] == profile_id), None)
        if idx is None:
            raise HTTPException(status_code=404, detail="Profile not found")
        if profiles["items"][idx]["owner"] != info["name"] and not has_role(info, "admin"):
            raise HTTPException(status_code=403, detail="Not your profile")
        gone = profiles["items"].pop(idx)
        _save_profiles(profiles)
    _drop_avatar_file(gone.get("avatar"))
    log_write(info, f"DELETE tweets/profiles/{profile_id}")
    return {"ok": True}


def _square(contents: bytes) -> "Image.Image":
    """The picture cropped to its centre square and shrunk to AVATAR_PX."""
    from PIL import Image, ImageOps
    from . import uploads
    img = ImageOps.exif_transpose(uploads.open_image(contents, AVATAR_PX))
    img = img.convert("RGB")
    side = min(img.size)
    left, top = (img.width - side) // 2, (img.height - side) // 2
    img = img.crop((left, top, left + side, top + side))
    return img.resize((AVATAR_PX, AVATAR_PX), Image.LANCZOS) if side > AVATAR_PX else img


@router.put("/api/tweets/profiles/{profile_id}/avatar")
async def set_profile_avatar(profile_id: int, file: UploadFile = File(...),
                             info: dict = Depends(get_token_info)):
    """Give a saved identity a picture. Only its owner can: a picture is part
    of passing as that account."""
    if file.content_type not in AVATAR_TYPES:
        raise HTTPException(status_code=415, detail="Picture must be JPEG, PNG, WebP or GIF")
    contents = await file.read(AVATAR_MAX_BYTES + 1)
    if len(contents) > AVATAR_MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"Picture must be {AVATAR_MAX_BYTES // (1024 * 1024)} MB or smaller")
    try:
        img = _square(contents)
    except Exception:
        raise HTTPException(status_code=422, detail="Could not read that picture")
    key = secrets.token_hex(8)
    with _tweets_lock:
        profiles = _load_profiles()
        p = next((p for p in profiles["items"] if p["id"] == profile_id), None)
        if p is None or p["owner"] != info["name"]:
            raise HTTPException(status_code=404, detail="Profile not found")
        TWEET_AVATARS_DIR.mkdir(parents=True, exist_ok=True)
        img.save(TWEET_AVATARS_DIR / f"{key}.jpg", "JPEG", quality=88, optimize=True)
        old, p["avatar"] = p.get("avatar"), key
        _save_profiles(profiles)
    _drop_avatar_file(old)
    log_write(info, f"PUT tweets/profiles/{profile_id}/avatar — @{p['handle']}")
    return _profile_out(p)


@router.delete("/api/tweets/profiles/{profile_id}/avatar")
def delete_profile_avatar(profile_id: int, info: dict = Depends(get_token_info)):
    with _tweets_lock:
        profiles = _load_profiles()
        p = next((p for p in profiles["items"] if p["id"] == profile_id), None)
        if p is None:
            raise HTTPException(status_code=404, detail="Profile not found")
        if p["owner"] != info["name"] and not has_role(info, "admin"):
            raise HTTPException(status_code=403, detail="Not your profile")
        old = p.pop("avatar", None)
        _save_profiles(profiles)
    _drop_avatar_file(old)
    log_write(info, f"DELETE tweets/profiles/{profile_id}/avatar")
    return _profile_out(p)


@router.get("/api/tweets/avatars/{name}")
def get_profile_avatar(name: str):
    key = name.removesuffix(".jpg")
    path = TWEET_AVATARS_DIR / f"{key}.jpg"
    if not AVATAR_KEY_RE.match(key) or not path.exists():
        raise HTTPException(status_code=404, detail="No such picture")
    # A new picture gets a new key, so this one never changes.
    return FileResponse(str(path), media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.post("/api/tweets/member")
def post_member_tweet(body: MemberTweet, info: dict = Depends(get_token_info)):
    me = info["name"]
    now = datetime.now(timezone.utc)
    with _tweets_lock:
        store = _load_store()
        profiles = _load_profiles()
        day_ago = (now.timestamp() - 86400)
        recent = [t for t in store["items"] if t.get("poster") == me and t.get("source") != "rumor"
                  and datetime.fromisoformat(t["created_at"]).timestamp() > day_ago]
        if len(recent) >= MEMBER_DAILY_LIMIT and not has_role(info, "admin"):
            raise HTTPException(status_code=429, detail=f"{MEMBER_DAILY_LIMIT} tweets a day — try again later")

        profile_id = None
        if body.identity == "self":
            ident = Identity(handle=_self_handle(me), name=me, team=_member_team(me))
        elif body.identity == "profile":
            p = next((p for p in profiles["items"] if p["id"] == body.profile_id and p["owner"] == me), None)
            if p is None:
                raise HTTPException(status_code=404, detail="Profile not found")
            ident, profile_id = Identity(handle=p["handle"], name=p["name"], team=p.get("team")), p["id"]
        else:
            if not body.handle or not body.name:
                raise HTTPException(status_code=422, detail="A made-up identity needs a handle and a name")
            try:
                ident = Identity(handle=body.handle, name=body.name, team=body.team)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc).splitlines()[-1])
            _claim(ident.handle, me, store["items"], profiles["items"])
            if body.save:
                profile_id = _add_profile(ident, me, store["items"], profiles)["id"]
                _save_profiles(profiles)

        known = {t["id"] for t in store["items"]}
        for k in ("reply_to", "quote_of"):
            v = getattr(body, k)
            if v is not None and v not in known:
                raise HTTPException(status_code=404, detail="That tweet is gone")
        if body.image:
            with _uploads_lock:
                uploads = _load_uploads()
                if (uploads.get(body.image) or {}).get("owner") != me or not tweet_images.path_of(body.image):
                    raise HTTPException(status_code=404, detail="That picture isn't yours, or has expired. Add it again")
                uploads.pop(body.image)
                _save_uploads(uploads)

        store["seq"] += 1
        item = {"id": store["seq"], "date": league_today_str(), "created_at": now.isoformat(),
                "poster": me, "source": "member", "identity": body.identity,
                "profile_id": profile_id, "handle": ident.handle, "name": ident.name,
                "text": body.text, "teams": [], "slug": None, "team": ident.team,
                "likes": 0, "retweets": 0, "reply_to": body.reply_to, "quote_of": body.quote_of}
        if body.image:
            item["image"] = body.image
        store["items"].append(item)
        _save_store(store)
        by_id = {t["id"]: t for t in store["items"]}
    out = _public(item, me, _avatars(), by_id)
    _notify([out])
    log_write(info, f"POST tweets/member — #{item['id']} as @{item['handle']}")
    return out


# ── The Rumor Mill ────────────────────────────────────────────────────────────
#
# A member pays to have @NBNRumorMill pass on what they're hearing. The
# template is random and never the member's choice: that is part of the fun.
# Every frame quotes the member's words whole and every source is one person
# in the singular, so any pairing reads as a sentence ("tells me", "Their
# words"). tests/test_tweets.py checks every pairing fits in a tweet.

RUMOR_HANDLE = "NBNRumorMill"
RUMOR_NAME = "NBN Rumor Mill"
RUMOR_PRICE = 200
RUMOR_MAX = 190          # the longest frame and source leave room for this
RESERVED_HANDLES = {RUMOR_HANDLE.lower()}

RUMOR_SOURCES = (
    "a league executive",
    "one league executive",
    "a rival GM",
    "a rival front office",
    "someone close to the situation",
    "a person familiar with the talks",
    "a source with knowledge of the situation",
    "an assistant GM",
    "a longtime scout",
    "someone in the league office",
    "a front office source",
    "a well-connected agent",
    "a team insider",
)

RUMOR_FRAMES = (
    'Hearing from {source}: "{q}"',
    '{Source} tells me: "{q}"',
    'Per {source}: "{q}"',
    'The word from {source}: "{q}"',
    'Rumblings around the league. {Source}, to me: "{q}"',
    'Just got off the phone with {source}. Their words: "{q}"',
    'Grain of salt, but {source} is telling people: "{q}"',
    'Not confirmed, but here\'s what {source} told me: "{q}"',
    'Something to keep an eye on. From {source}: "{q}"',
    'Floating around league circles, via {source}: "{q}"',
    'Take it for what it\'s worth. {Source}: "{q}"',
    '\U0001F6A8 Rumor mill: {source} says "{q}"',
)


def rumor_quote(text: str) -> str:
    """The member's words as they'll sit inside the frame's quote marks: one
    line, no wrapping quotes of their own, inner double quotes made single."""
    q = " ".join(text.split())
    q = q.strip("\"'\u201c\u201d\u2018\u2019 ")
    return q.replace('"', "'").replace("\u201c", "'").replace("\u201d", "'")


def rumor_text(quote: str, rng=secrets.SystemRandom()) -> str:
    source = rng.choice(RUMOR_SOURCES)
    return rng.choice(RUMOR_FRAMES).format(source=source, Source=source[0].upper() + source[1:], q=quote)


class RumorIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=RUMOR_MAX)


@router.post("/api/tweets/rumor")
def post_rumor(body: RumorIn, info: dict = Depends(get_token_info)):
    """Leak a rumor: NB¥200, posted as @NBNRumorMill. The charge and the tweet
    land together or not at all."""
    from . import wallet
    wallet.require_enabled("rumor")
    me = info["name"]
    quote = rumor_quote(body.text)
    if not quote:
        raise HTTPException(status_code=422, detail="Say what you're hearing")
    now = datetime.now(timezone.utc)
    with _tweets_lock, wallet.lock:
        store = _load_store()
        n = store["seq"] + 1
        ref = f"rumor:{n}"
        wallet.debit(me, RUMOR_PRICE, "rumor", "Rumor Mill", ref=ref)
        store["seq"] = n
        item = {"id": n, "date": league_today_str(), "created_at": now.isoformat(),
                "poster": me, "source": "rumor", "identity": "rumor", "profile_id": None,
                "handle": RUMOR_HANDLE, "name": RUMOR_NAME, "text": rumor_text(quote),
                "teams": [], "slug": None, "team": None, "likes": 0, "retweets": 0,
                "reply_to": None, "quote_of": None}
        store["items"].append(item)
        try:
            _save_store(store)
        except Exception:
            wallet.credit(me, RUMOR_PRICE, "rumor_refund", "Refund: rumor failed to post", ref=ref)
            raise
    out = _public(item, me)
    _notify([out])
    log_write(info, f"POST tweets/rumor — #{n}")
    return out


@router.get("/api/tweets/{tweet_id}/poster")
def tweet_poster(tweet_id: int, _: dict = Depends(require_admin)):
    t = next((t for t in _load_store()["items"] if t["id"] == tweet_id), None)
    if t is None:
        raise HTTPException(status_code=404, detail="Tweet not found")
    return {"id": t["id"], "handle": t["handle"], "poster": t.get("poster") or t.get("author"),
            "identity": t.get("identity") or "official"}


# ── Pictures ──────────────────────────────────────────────────────────────────
#
# A member's photo is uploaded first and named on the tweet after, so the post
# box can show it before posting. Until then it is held in TWEET_UPLOADS_FILE
# as {name: {owner, at}}: only its uploader can put it on a tweet, and one not
# used within UPLOAD_TTL is deleted at the next upload.

PHOTO_MAX_BYTES = 10 * 1024 * 1024
PHOTO_TYPES = AVATAR_TYPES
UPLOAD_TTL = 86400          # seconds an unused upload is kept
MAX_PENDING_UPLOADS = 5     # per member, unused at once
_uploads_lock = threading.Lock()


def _load_uploads() -> dict:
    return _load_json(TWEET_UPLOADS_FILE, {})


def _save_uploads(store: dict):
    _save_json(TWEET_UPLOADS_FILE, store)


@router.post("/api/tweets/images")
async def upload_tweet_image(file: UploadFile = File(...), info: dict = Depends(get_token_info)):
    if file.content_type not in PHOTO_TYPES:
        raise HTTPException(status_code=415, detail="Picture must be JPEG, PNG, WebP or GIF")
    contents = await file.read(PHOTO_MAX_BYTES + 1)
    if len(contents) > PHOTO_MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"Picture must be {PHOTO_MAX_BYTES // (1024 * 1024)} MB or smaller")
    me, now = info["name"], datetime.now(timezone.utc)
    with _uploads_lock:
        uploads = _load_uploads()
        for name, u in list(uploads.items()):
            if now.timestamp() - datetime.fromisoformat(u["at"]).timestamp() > UPLOAD_TTL:
                tweet_images.drop(name)
                uploads.pop(name)
        mine = sorted((u["at"], n) for n, u in uploads.items() if u["owner"] == me)
        while len(mine) >= MAX_PENDING_UPLOADS:   # the oldest unused one makes room
            tweet_images.drop(mine[0][1])
            uploads.pop(mine.pop(0)[1])
        try:
            name = tweet_images.save_photo(contents)
        except tweet_images.ImageError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        uploads[name] = {"owner": me, "at": now.isoformat()}
        _save_uploads(uploads)
    return {"image": name, "image_url": tweet_images.url_of(name)}


@router.get("/api/tweets/images/{name}")
def get_tweet_image(name: str):
    path = tweet_images.path_of(name)
    if not path:
        raise HTTPException(status_code=404, detail="No such picture")
    return FileResponse(str(path), media_type="image/png" if name.endswith(".png") else "image/jpeg",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})
