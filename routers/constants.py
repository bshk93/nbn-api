import logging
import sys
import threading
import os
from pathlib import Path

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("nbn-api")

DATA_DIR  = Path("/var/lib/nothing-but-stats")
# The stats build writes here (nbn-today/build/job.R, NBN_OUT_DIR). Until
# 2026-08-18 these files were reachable through symlinks in the site repo, and
# several routers still read them by that path; the symlinks are gone, so
# anything reading build output points here instead. League state the API owns
# (rosters, picks, bios) stays at DATA_DIR itself.
DERIVED_DIR = DATA_DIR / "derived"
AVATARS_DIR = DATA_DIR / "avatars"
# Square headshots cached from each bio's photo_url — routers/headshots.py.
# Rebuildable, so not backed up.
HEADSHOTS_DIR = DATA_DIR / "headshots"
PENDING_BOXSCORES_DIR  = DATA_DIR / "pending-boxscores"
# Committed games' screenshots, kept 14 days — routers/boxscore_shots.py.
KEPT_BOXSCORES_DIR     = DATA_DIR / "boxscore-screenshots"
MANUAL_QUEUE_FILE      = DATA_DIR / "pending-manual-queue.json"
BUILD_STATUS_FILE  = DATA_DIR / "build-status.json"
# The live site checkout (nbn-today). /var/www/nbn.today is a symlink to it.
# NBN_SITE_DIR overrides it, for every module that reads site files.
SITE_DIR           = Path(os.environ.get("NBN_SITE_DIR", "/home/skim/projects/nbn-today"))
BUILD_SCRIPT       = SITE_DIR / "build" / "build.sh"
TOKENS_FILE        = DATA_DIR / "tokens.json"
MEMBERS_FILE       = DATA_DIR / "members.json"
TRADING_BLOCK_FILE = DATA_DIR / "trading-block.json"
PLAYER_BIOS_FILE   = DATA_DIR / "player-bios.json"
OVR_FILE           = DATA_DIR / "ovr-history.json"
ATTRIBUTES_FILE    = DATA_DIR / "player-attributes.json"
CAP_LEVELS_FILE    = DATA_DIR / "cap-levels.json"
ROOKIE_SCALE_FILE  = DATA_DIR / "rookie-scale.json"
PICKS_FILE         = DATA_DIR / "draft-picks.csv"
TRANSACTIONS_FILE  = DATA_DIR / "transactions.json"
TEAM_STATE_FILE    = DATA_DIR / "team-state.json"
ROOM_ZONE_BASELINE_FILE = DATA_DIR / "room-zone-baseline.json"
TRADE_EXCEPTIONS_FILE = DATA_DIR / "trade-exceptions.json"
LEAGUE_STATE_FILE  = DATA_DIR / "league-state.json"
AWARDS_CONFIG_FILE    = DATA_DIR / "awards-config.json"
AWARDS_HISTORY_FILE   = DATA_DIR / "awards-history.json"
CALENDAR_EVENTS_FILE  = DATA_DIR / "calendar-events.json"
CALENDAR_GAMES_FILE   = DATA_DIR / "calendar-games.json"
# One file per season of the league's game schedule — `schedule-26-27.json`.
# Seeded from the real NBA schedule by nbn-today/build/load_nba_schedule.py and
# mutable from there on (routers/schedule.py), because NBN's in-season cup does
# not follow the NBA's: the 60 group games are ours to reassign and the NBA's
# knockout round is not reproduced at all.
SCHEDULE_FILE_FMT = "schedule-{season}.json"
BETS_FILE     = DATA_DIR / "bets.json"
# NB¥ balances and the ledger are routers/wallet.py's. The pre-reset ledger,
# bets-ledger.json, is kept as history and nothing writes it.
BIO_REWARDS_FILE = DATA_DIR / "bio-rewards.json"
INVEST_HOLDINGS_FILE = DATA_DIR / "invest-holdings.json"
INVEST_TRADES_FILE   = DATA_DIR / "invest-trades.json"
INVEST_MARKET_FILE   = DATA_DIR / "invest-market.json"
PROPOSALS_FILE = DATA_DIR / "proposals.json"
NEWS_DIR       = DATA_DIR / "news"            # one file per article — see routers/news.py
TIPS_FILE      = DATA_DIR / "tips.json"
CONSTITUTION_FILE = DATA_DIR / "constitution.json"
TRIVIA_SCORES_PATH = DATA_DIR / "trivia-scores.json"
STRIKES_FILE       = DATA_DIR / "strikes.json"
DRAFT_LIVE_FILE    = DATA_DIR / "draft-live.json"
DRAFT_SNAPSHOT_FILE = DATA_DIR / "draft-snapshot.json"
# Isolated picks file the live-draft show writes to (reassigns + selections), so the
# broadcast never mutates the permanent draft-picks.csv the transactions pipeline owns.
DRAFT_LIVE_PICKS_FILE = DATA_DIR / "draft-live-picks.csv"
# Member draft-pick grades: { "<year>": { "<slug>": { "<member>": "A" } } }
DRAFT_GRADES_FILE = DATA_DIR / "draft-grades.json"
SUGGESTIONS_FILE = DATA_DIR / "suggestions.json"
QUADRANTS_FILE = DATA_DIR / "quadrants.json"
TWEETS_FILE = DATA_DIR / "tweets.json"       # NBN Twitter, the homepage card — routers/tweets.py
TWEET_PROFILES_FILE = DATA_DIR / "tweet-profiles.json"  # members' saved tweet identities — routers/tweets.py
TWEET_AVATARS_DIR = DATA_DIR / "tweet-avatars"          # those identities' profile pictures — routers/tweets.py
TWEET_IMAGES_DIR = DATA_DIR / "tweet-images"            # pictures on tweets: cards, screenshots, photos — routers/tweet_images.py
TWEET_UPLOADS_FILE = DATA_DIR / "tweet-uploads.json"    # members' photos not yet on a tweet — routers/tweets.py
# Trade Request Committee — see nbn-today/docs/trc-trade-pipeline.md.
TRADE_REQUESTS_FILE = DATA_DIR / "trade-requests.json"
# PDC free agency — see nbn-today/docs/pdc-free-agency-spec.md § 4.
FA_STATE_FILE   = DATA_DIR / "fa-state.json"    # mode, rounds, per-player status + sub-committees
FA_OFFERS_FILE  = DATA_DIR / "fa-offers.json"   # the offers themselves
FA_BALLOTS_FILE = DATA_DIR / "fa-ballots.json"  # {player: {round_id: {ballots, final}}}
# PDC extensions (§ 6.2/6.3) — see nbn-today/docs/poext-extension-pipeline.md
# § 3-4. Deliberately separate files from the FA ones above even though the
# object shapes are close cousins: no round_id/mode concept, one proposal
# live per player rather than N competing offers, and — per that doc's D14 —
# claim state must never be shared across the two pipelines for the same
# player, which is trivially true when they're not even in the same file.
POEXT_PROPOSALS_FILE = DATA_DIR / "poext-proposals.json"  # the proposals themselves
POEXT_STATE_FILE     = DATA_DIR / "poext-state.json"      # per-player: agent claim, subcommittee, rejection counter
POEXT_VOTES_FILE     = DATA_DIR / "poext-votes.json"      # {proposal_id: {member: {vote, note, at}}}
# Negotiation threads (routers/negotiation.py): who last read which thread,
# {member: {"offer:<id>" | "extension:<id>": iso_ts}}. The messages themselves
# live on the offer or proposal record.
THREAD_READS_FILE    = DATA_DIR / "thread-reads.json"
# Opaque browser sessions ({id: {member, created_at, expires_at, ua_hint}}) — the
# cookie that makes a member signed in across *.nbn.today without a second paste
# of their token. See auth.py and the spec's § 3.3.
SESSIONS_FILE   = DATA_DIR / "sessions.json"
JOIN_SUBMISSIONS_FILE = DATA_DIR / "join-submissions.json"
JOIN_BLACKLIST_FILE   = DATA_DIR / "join-blacklist.json"
MEMBER_SEEN_FILE      = DATA_DIR / "member-seen.json"
# Per-member notifications: { "<member>": [{id, ts, text, link, read}] }
INBOX_FILE = DATA_DIR / "inboxes.json"
INBOX_PREFS_FILE = DATA_DIR / "inbox_prefs.json"
# Discord FA-signing backfill state — see
# nbn-api/docs/discord-transaction-backfill.md. The flagged bucket is the set of
# candidates a human still has to judge; the submitted-state file is written on
# submission so the standalone backfill scripts can't later re-submit the same
# candidate as a duplicate transaction. These were also the question bank for
# the "Clean Up the Poo Poo" member game's discord_fa gap type, which was
# retired 2026-09-19 — nothing serves them over HTTP now, and the scripts are
# the only remaining reader.
DISCORD_FA_RESOLVED_FILE  = DATA_DIR / "discord-fa-signings-resolved.json"
DISCORD_FA_SUBMITTED_FILE = DATA_DIR / "discord-fa-signings-submitted.json"
# Per-team 2K coach profile, submitted by the team's own role and entered into
# the game by a streamer. Keyed by team abbr — see routers/coaching_settings.py.
COACHING_SETTINGS_FILE = DATA_DIR / "coaching-settings.json"
POSITION_CHECKS_FILE = DATA_DIR / "position-checks.json"
# A team's free-text note to whoever streams its games, cleared by a streamer.
COACHING_NOTES_FILE = DATA_DIR / "coaching-notes.json"
# Every version of a team's coach profile, rotation and streamer note, one
# line per save/entry, append-only — see routers/coaching_history.py.
COACHING_HISTORY_FILE = DATA_DIR / "coaching-history.jsonl"
# Per-date streaming status — a day of games marked done, and its YouTube VOD
# link. Keyed by date — see routers/streaming_days.py.
STREAMING_DAYS_FILE = DATA_DIR / "streaming-days.json"
# The YouTube poller's memory: the channel id once resolved, and every video
# it has seen with what became of it. See routers/youtube_vods.py.
YOUTUBE_VODS_FILE = DATA_DIR / "youtube-vods.json"
# NBNFL (the sister American-football league) — one team's regular-season
# games only. { "games": [{id, season, week, date, home, away, home_score,
# away_score, stats: [{player, team, category, stats: {...}}]}] }. Every stat
# line is that team's; totals are computed by the page. See routers/nbnfl.py.
NBNFL_FILE = DATA_DIR / "nbnfl.json"
# The whole NBNFL league's Members list — who runs which team there. Owned and
# written by nbnfl-api (nfl.nbn.today, the commissioner edits it on his own
# Members page); this API only reads it, for /members. See routers/nbnfl.py.
NBNFL_LEAGUE_MEMBERS_FILE = Path(os.environ.get(
    "NBNFL_LEAGUE_DIR", "/var/lib/nothingbutnfl/league")) / "parts" / "members.json"
# IRL feed — real-world game logs for the players on a fantasy roster, kept
# entirely apart from NBN's own stats. The rosters are hand-kept (sport →
# roster key → players with their ESPN id); the cache is one file per player,
# written by fetch_irl.py and refetchable at any time. See routers/irl.py.
# NBN slug → ESPN id for sports whose rosters are NBN's own (NBA):
# {"nba": {slug: espn_id}}. Auto-filled on an exact name + DOB match, hand-
# edited otherwise. Not regenerable as a whole, so it is backed up.
IRL_IDS_FILE = DATA_DIR / "irl-ids.json"
IRL_DIR = DATA_DIR / "irl"
# Which ratings changes (GET /api/ratings-changes) the updates committee has
# put into the league's 2K roster file: {"slug|date": {by, at}}. Hand-kept, so
# backed up.
RATINGS_UPDATED_FILE = DATA_DIR / "ratings-updated.json"
# Which ratings changes the updates committee has flagged as a special request:
# {"slug|date": {by, at}}. Only `updates` and admin can read or change it, so
# it is kept off the public GET /api/ratings-changes. Hand-kept, so backed up.
RATINGS_SPECIAL_FILE = DATA_DIR / "ratings-special.json"
# Which roster-changing transactions a streamer has put into the league's 2K
# roster file (routers/roster_entry.py): {txn_id: {by, at}}. Hand-kept, so
# backed up.
ROSTER_ENTRY_FILE = DATA_DIR / "roster-entry.json"
# Pick moves from trades the ledger only holds as text (2020-11 to 2026-02), read
# from the posts, Discord and the draft results (routers/pick_history.py). Hand-kept,
# so backed up.
PICK_HISTORY_FILE = DATA_DIR / "pick-history.json"

PICKS_HEADERS = ["YEAR", "ROUND", "ORIG", "OWNER", "PICK", "PLAYER", "PROTECTED", "SWAP_OWNER", "NOTES", "FROZEN", "FROZEN_REASON"]

_picks_lock         = threading.Lock()
_bio_rewards_lock   = threading.Lock()
_txn_lock           = threading.Lock()
_manual_queue_lock  = threading.Lock()
_ovr_lock      = threading.Lock()
_ratings_updated_lock = threading.Lock()
_ratings_special_lock = threading.Lock()
_roster_entry_lock = threading.Lock()
_state_lock    = threading.Lock()
_deadcap_lock  = threading.Lock()
_trade_exc_lock = threading.Lock()
_invest_lock   = threading.Lock()
_market_lock   = threading.Lock()
_coaching_lock = threading.Lock()
_streaming_days_lock = threading.Lock()
_build_trigger_lock = threading.Lock()
_donations_lock = threading.Lock()
_nbnfl_lock = threading.Lock()

VALID_TEAMS = {
    "ATL", "BKN", "BOS", "CHA", "CHI", "CLE", "DAL", "DEN", "DET", "GSW",
    "HOU", "IND", "LAC", "LAL", "MEM", "MIA", "MIL", "MIN", "NOP", "NYK",
    "OKC", "ORL", "PHI", "PHX", "POR", "SAC", "SAS", "TOR", "UTA", "WAS",
}

TEAM_NAMES = {
    "ATL": "Atlanta Hawks", "BKN": "Brooklyn Nets", "BOS": "Boston Celtics",
    "CHA": "Charlotte Hornets", "CHI": "Chicago Bulls", "CLE": "Cleveland Cavaliers",
    "DAL": "Dallas Mavericks", "DEN": "Denver Nuggets", "DET": "Detroit Pistons",
    "GSW": "Golden State Warriors", "HOU": "Houston Rockets", "IND": "Indiana Pacers",
    "LAC": "LA Clippers", "LAL": "Los Angeles Lakers", "MEM": "Memphis Grizzlies",
    "MIA": "Miami Heat", "MIL": "Milwaukee Bucks", "MIN": "Minnesota Timberwolves",
    "NOP": "New Orleans Pelicans", "NYK": "New York Knicks", "OKC": "Oklahoma City Thunder",
    "ORL": "Orlando Magic", "PHI": "Philadelphia 76ers", "PHX": "Phoenix Suns",
    "POR": "Portland Trail Blazers", "SAC": "Sacramento Kings", "SAS": "San Antonio Spurs",
    "TOR": "Toronto Raptors", "UTA": "Utah Jazz", "WAS": "Washington Wizards",
}

VALID_ROLES = {
    "admin", "rosters", "bod", "curator", "stats", "bookie",
    # Player Development Committee — see nbn-today/docs/pdc-free-agency-spec.md.
    # `fac`/`fac_head` gate free-agency review on pdc.nbn.today; `poext`/
    # `poext_head` are the player-option/extension committee's equivalents,
    # reserved now so membership can be granted before that side is built.
    # `agent` sits between a closed offer window and a sub-committee ballot
    # (§ 4.7): agents claim players off a shared queue, negotiate the offers
    # down to a final set, and either advance the survivors or finalize an
    # uncontested one. `agent` is a single role shared across FA and
    # extensions (decided 2026-08-18, docs/poext-extension-pipeline.md § 2.9)
    # — the agent represents the player, not either committee, so the same
    # person claims/negotiates on both sides. Claim state (`blocked_teams`)
    # still lives on separate per-pipeline objects; sharing the role does not
    # mean sharing a claim record.
    "fac", "fac_head", "agent", "poext", "poext_head",
    # Claims a game on the schedule as one they intend to stream. The only
    # role whose whole grant is over its holder's *own* name on a shared
    # object — POST /api/schedule/{id}/streamer takes no member argument, so
    # it cannot sign anyone else up, and it is the one write here that needs
    # no committee or board standing behind it.
    "streamer",
    # Trade Request Committee — see nbn-today/docs/trc-trade-pipeline.md.
    # `trc` reviews and ballots (fairness, not legality — that's already
    # `_validate_trade`) on team-submitted trade requests; `trc_head` finalizes
    # (applies the trade for real) or rejects. A `trc` member can finalize too,
    # once a head's vote is among the approvals. `trc_head` is also let through
    # POST /api/transactions' trade branch (see create_transaction), scoped to
    # type=="trade" only — it is not a `rosters` substitute for anything else.
    "trc", "trc_head",
    # Updates committee: ticks off each change on /ratings-changes once it has
    # been entered into the league's 2K roster file. Grants nothing else.
    "updates",
    # Recruiting committee: reads the join form's applications (GET /api/join),
    # without the IP and browser data, which stay admin-only.
    "recruiter",
} | {t.lower() for t in VALID_TEAMS}

# Roles that are implicitly granted by holding another role
ROLE_IMPLIES: dict[str, set[str]] = {
    "bod": {"rosters", "curator"},
    # A committee head is also a member of their own committee, and of no other.
    # `bod` deliberately does NOT imply `fac` — sub-committee membership is a
    # specific per-player assignment, and a board-wide implication would put
    # every board member on every ballot roster.
    #
    # `fac_head → agent` / `poext_head → agent` keep § 4.7 (and its poext
    # analogue) from deadlocking: agents claim players themselves and an agent
    # may not claim one their own team is bidding on, so with every agent
    # conflicted out somebody has to be able to act. Because `agent` is one
    # shared role (see the VALID_ROLES comment above), each grant is a side
    # door into the *other* committee's agent duties too — a fac_head is also
    # a poext agent, and vice versa. Accepted deliberately: heads are already
    # trusted at that level, and building a scoped "agent, but only for your
    # own committee's deadlock" variant isn't worth it for two heads. `agent`
    # itself still implies nothing, and in particular not `fac`/`poext`, which
    # would put an agent on a ballot roster (§ 2: the two sets are meant to be
    # disjoint people).
    "fac_head": {"fac", "agent"},
    "poext_head": {"poext", "agent"},
    # A TRC head is also a TRC member. Deliberately not implied by `bod`,
    # same reasoning as `fac`/`poext` above — committee membership is a
    # specific grant, not a board-wide one.
    "trc_head": {"trc"},
}

CURATOR_FIELDS = {
    "name", "dob", "college", "country",
    "draft_year", "draft_round", "draft_pick",
    "photo_url", "height", "weight", "wingspan", "jersey_number", "retired",
}

# Fields eligible for the bio-fill NB¥ reward (excludes name/pos set at creation,
# jersey_number set by team owners, and retired which is a status flag)
BIO_REWARD_FIELDS = frozenset({
    "dob", "college", "country",
    "draft_year", "draft_round", "draft_pick",
    "photo_url", "height", "weight", "wingspan",
})

ROSTER_MAX = 15            # regular-season standard-roster limit (Article II)
ROSTER_OFFSEASON_MAX = 20  # offseason ceiling; teams must trim to ROSTER_MAX before the season
ROSTER_MIN = 14            # standard-roster minimum, year-round (§ 2.1) — trade legality is judged against this full floor (§ 2.1a)
ROSTER_CHARGE_MIN = 12     # real, persisted Empty Roster Charge floor (§ 2.1a) — narrower than ROSTER_MIN; below 12 the charge counts as real guaranteed salary, not just a trade-legality mock
TWO_WAY_GAME_LIMIT = 50    # regular-season games a two-way player may play in a season (§ 2.2)
TWO_WAY_MAX = 3            # G-League two-way slots, outside the standard limit (§ 2.2). No offseason band, unlike ROSTER_MAX/ROSTER_OFFSEASON_MAX — § 2.2 grants none
TRADE_LIMIT = 15           # § 4.5: trades per team per league year (July 1 – June 30); draft-day trades and one deadline-day trade don't count
TRADE_LIMIT_FROM = "26-27"  # § 4.5: "Effective 2026-27" — no limit is counted for earlier league years

# § 4.2: the NBA's $7.5M matching amount was set in 2023-24 and grows with the cap
SALARY_MATCH_BASE = 7_500_000
SALARY_MATCH_BASE_CAP = 136_021_000
