import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from etag import ETagMiddleware

from routers import audit as audit_ctx
from routers import auth, players, roster_picks, picks_structure, pick_history, trade_tree, transactions, boxscores, game_highs, player_insights, playoff_odds, bets, proposals, misc, tips, perry, poeltl, strikes, draft, invest, news, og, discord, trade_finder, picks_preview, suggestions, google_sheets, free_agency, roster_log_relay, waivers, inbox, poext, themes, cap_history, poopoo, schedule, coaching_settings, coaching_history, streaming_days, donations, nbnfl, irl, trade_requests, nbyen, markets, lore, game_starters, on_this_day, fair_value, stream_live, game_day, stream_notify, pickem, player_of_week, youtube_vods, injuries, tetris, headshots, quadrants, tweets, arenas, bird_rights, home, stream_sim, stream_planner, roster_entry, years_of_service, tonight, tonight_card, parse_request, picks_resolve, nfl_accounts, nfl_bets, results_post, trade_locks, negotiation, fo_notify, wallet, client_log, trade_votes, staffing, prospects, cards, card_game, card_market
from routers.picks_scheduler import start_picks_horizon_scheduler
from routers.roster_log_relay import start_roster_log_relay
from routers.youtube_vods import start_youtube_vods
from routers.tradeblock_board import start_tradeblock_board
from routers import odds_refresh

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)

logger = logging.getLogger("nbn-api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Finish a payment a crash cut short. A failure is logged, not fatal: the next
    # NB¥ movement tries again, and the rest of the API doesn't depend on it.
    try:
        wallet.recover()
    except Exception:
        logger.exception("wallet: recovery at startup failed")
    start_picks_horizon_scheduler()
    start_roster_log_relay()
    start_youtube_vods()
    start_tradeblock_board()
    odds_refresh.enable()
    fo_notify.enable()
    fo_notify.start_fo_notify()
    try:
        players.reconcile_positions_now(force=True)
    except Exception as exc:
        logger.warning("positions: startup reconcile failed: %s", exc)
    yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def audit_context(request: Request, call_next):
    """Open the per-request context routers/audit.py stamps onto every edit.

    Set here rather than in the auth dependency because the dict must exist
    *before* the downstream task is spawned — a child task copies the context at
    creation, so `set()` from inside a dependency would not reach the endpoint.
    `set_actor` mutates this dict rather than replacing it."""
    audit_ctx.begin_request(request.method, request.url.path)
    return await call_next(request)


@app.middleware("http")
async def refreeze_positions(request: Request, call_next):
    """A player who joined a new team gets his positions frozen again from 2K
    (routers/players.py, "Positions"). Roster files are written from a dozen
    paths, several of which save the bios after the roster, so this runs once
    the write request is done rather than inside any one of them. Cheap when
    nothing moved: it compares roster file mtimes first."""
    response = await call_next(request)
    if request.method != "GET" and response.status_code < 400:
        try:
            await run_in_threadpool(players.reconcile_positions_now)
        except Exception as exc:
            logger.warning("positions: reconcile after %s %s failed: %s",
                           request.method, request.url.path, exc)
    return response


# ETags on JSON GETs (etag.py). Added before CORS, so it sits inside it.
app.add_middleware(ETagMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://nbn.today", "https://news.nbn.today"],
    allow_methods=["GET", "PUT", "POST", "DELETE", "PATCH"],
    allow_headers=["Authorization", "Content-Type"],
)

app.include_router(auth.router)
app.include_router(nfl_accounts.router)
app.include_router(nfl_bets.router)
app.include_router(years_of_service.router)
app.include_router(tonight.router)
app.include_router(tonight_card.router)
app.include_router(players.router)
app.include_router(roster_picks.router)
app.include_router(picks_structure.router)   # rosters: checked band/swap corrections
app.include_router(pick_history.router)      # text-era pick moves, for provenance and trade trees
app.include_router(trade_tree.router)        # what one team turned a trade into
app.include_router(picks_preview.router)   # additive: GET /api/picks-preview (conveyance model)
app.include_router(picks_resolve.router)   # POST /api/picks/resolve (lottery page)
app.include_router(transactions.router)
app.include_router(boxscores.router)
app.include_router(parse_request.router)   # POST /api/boxscores/parse-request — fire the /parse-boxscores cloud task
app.include_router(game_highs.router)    # GET /api/game-highs, behind /stats/highs
app.include_router(player_insights.router)  # GET /api/players/{slug}/insights — feats, streaks, teammates
app.include_router(playoff_odds.router)     # GET /api/playoff-odds (+ /history), behind /standings; computed by nbn-playoff-odds.timer
app.include_router(fair_value.router)       # GET /api/fair-value (+ /history), behind the /finances Market tab; computed after the playoff odds
app.include_router(bets.router)
app.include_router(proposals.router)
app.include_router(misc.router)
app.include_router(tips.router)
app.include_router(perry.router)
app.include_router(poeltl.router)
app.include_router(strikes.router)
app.include_router(draft.router)
app.include_router(invest.router)
app.include_router(news.router)
app.include_router(prospects.router)
app.include_router(og.router)              # link-preview heads for the client-side per-item pages
app.include_router(discord.router)
app.include_router(trade_finder.router)
app.include_router(suggestions.router)
app.include_router(google_sheets.router)   # POST /api/trade-sheet — publish a workbook to Drive
app.include_router(free_agency.router)     # GET /api/fa/pool — PDC free-agency Phase 1 (nbn-today/docs/pdc-free-agency-spec.md)
app.include_router(roster_log_relay.router)  # mirrors the transaction channels into #roster-log
app.include_router(waivers.router)         # § 5.1 waiver wire (nbn-today/docs/waiver-wire-spec.md)
app.include_router(inbox.router)           # per-member notifications (GET /api/inbox)
app.include_router(themes.router)          # unlockable NB¥ site themes (GET /api/themes)
app.include_router(poext.router)           # § 6.2/6.3 extension pipeline — nbn-today/docs/poext-extension-pipeline.md
app.include_router(cap_history.router)     # daily cap/apron snapshot per team — the § 7.3 lookback's input
app.include_router(poopoo.router)          # read-only slice of build/poopoo.py's sheet-vs-site diff, for team pages
app.include_router(schedule.router)        # the league game schedule, seeded from the NBA's and editable from there
app.include_router(roster_entry.router)  # roster moves a streamer still has to make in 2K
app.include_router(coaching_settings.router)  # per-team 2K coach profile, team-submitted, streamer-entered
app.include_router(coaching_history.router)   # every version of it, private to the team
app.include_router(youtube_vods.router)  # finds each game's YouTube video from the channel feed
app.include_router(streaming_days.router)  # per-date streaming status: day marked done, YouTube VOD link
app.include_router(donations.router)       # league funding tracker — GET public, POST/PUT gated to bod
app.include_router(nbnfl.router)           # NBNFL — one team's game log and stats, entered by the stats role
app.include_router(irl.router)             # IRL feed — real-world game logs for a fantasy roster, from ESPN; apart from NBN stats
app.include_router(trade_requests.router)  # Trade Request Committee — nbn-today/docs/trc-trade-pipeline.md
app.include_router(markets.router)          # futures markets on /bet
app.include_router(nbyen.router)           # public read of NB¥ balances and the ledger, for /nbyen
app.include_router(lore.router)            # league lore for NBN Today writers — $DATA_DIR/lore/*.md, member-read
app.include_router(game_starters.router)   # who started each game, from the entered coaching settings
app.include_router(on_this_day.router)     # homepage On This Day: past seasons' games, clinches, trades
app.include_router(player_of_week.router)  # Players of the Week and Month: East and West winners by formula
app.include_router(stream_live.router)     # homepage live banner: is twitch.tv/nothingbutnet live
app.include_router(game_day.router)        # which day's games are "now": the live stream's night, past midnight
app.include_router(stream_notify.router)   # Twitch EventSub: post to #leaguetalk when the stream goes live
app.include_router(pickem.router)           # /pickem: daily six-man fantasy lineups on NBN box scores
app.include_router(injuries.router)         # the 2K injury report: upload, parse, /injuries, #injury-report
app.include_router(tetris.router)           # homepage Tetris card's leaderboard: members' best scores
app.include_router(cards.router)            # trading cards: the daily pack, pulls, stock and binders
app.include_router(card_market.router)      # trading cards: members selling each other cards for NB¥
app.include_router(card_game.router)        # trading cards: two fives play a game (the test page)
app.include_router(headshots.router)        # same-origin square headshots, so /frivolities can export a PNG
app.include_router(quadrants.router)        # saved quadrant charts — the /frivolities#quadrant gallery
app.include_router(bird_rights.router)      # GET /api/bird-rights: § 3.8 tier on every rostered hold, for team and player pages
app.include_router(staffing.router)         # GET/PUT /api/staffing: teams hiring a GM or coach, set from the team page
app.include_router(tweets.router)           # NBN Twitter: made-up posts on each game day, the homepage card
app.include_router(arenas.router)           # arena naming rights: members bid NB¥ to name any team's arena
app.include_router(stream_sim.router)       # GET /api/stream-vs-sim: streamed vs quick-simmed games, behind /stats/stream-sim
app.include_router(home.router)             # GET /api/home/team/{team}: the homepage team card in one request
app.include_router(stream_planner.router)   # GET /api/stream-planner: rank each day's games for the stream (streamer/admin)
app.include_router(results_post.router)     # POST /api/discord/post-results: a night's game results to #standings-and-stats (stats/rosters)
app.include_router(trade_locks.router)      # GET /api/trade-locks: players § 4.5 bars from a trade today, for /trade
app.include_router(negotiation.router)      # /api/fa/threads/*: one chat per FA offer and extension proposal (nbn-today/docs/negotiation-threads-spec.md)
app.include_router(fo_notify.router)        # /api/fo-notifications: each team's private Discord thread (routers/fo_notify.py)
app.include_router(trade_votes.router)      # /api/trade-votes: "Who won?" on each finalized trade, from Discord or /trades/
app.include_router(client_log.router)       # /api/clientlog: errors members' browsers hit, admin-read (routers/client_log.py)
