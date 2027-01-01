# Discord and Twitch

Every path between the API and Discord or Twitch that is not a transaction embed: slash commands, the #roster-log mirror, the live banner and the go-live post. Moved out of CLAUDE.md on 2026-11-16, word for word; CLAUDE.md keeps a one-line pointer per section.

## Discord slash commands

`routers/discord.py` — a single signed endpoint, `POST /api/discord/interactions`,
that Discord calls for every slash command, autocomplete keystroke and button.
Read-only against the stats CSVs and league files, except the NB¥ and `/link`
commands. No bot gateway / long-running process.

- **Signature:** every request is Ed25519-verified against `DISCORD_PUBLIC_KEY`
  (PyNaCl). Until that env var is set the endpoint 401s everything — which is the
  correct response to Discord's endpoint-validation probe.
- **Config:** `DISCORD_PUBLIC_KEY` is loaded from `/home/skim/projects/nbn-api/.env`
  (gitignored) via the unit's `EnvironmentFile`. After editing `.env`,
  `sudo systemctl restart nbn-api`.
- **One table:** `COMMANDS` in `routers/discord_commands.py` holds each command's
  Discord definition, its `/help` line and the function that answers it.
  `register_discord_commands.py` sends `discord_definitions()` to Discord,
  `dispatch()` answers, `autocomplete()` suggests and `help_response()` is built
  from the same rows; `tests/test_discord_commands.py` checks every row has a
  handler and help, and that the definitions meet Discord's limits.
- **Adding a command:** add a row to `COMMANDS` (the handler usually lives in
  `routers/discord_league.py` or `routers/discord.py`), then re-run
  `venv/bin/python register_discord_commands.py` from the live checkout after the
  deploy. `DISCORD_GUILD_ID` registers to one server instantly; global takes ~1h.
  The PUT replaces the whole set, so a command left out of the table disappears.
- **Options:** `auto` on an option names an autocomplete source (`player`,
  `team`, `season`, `leader_season`, `member`, `result_date`); the registered
  option gets `autocomplete: true` and typed text still works. A player
  suggestion's value is the slug, which `resolve_player` matches exactly. Team
  arguments accept an abbreviation, a city or a nickname (`resolve_team`), so no
  handler parses a team itself. `mine` on a team option makes it default to the
  team of the front office thread it was used in (`fo_channels`), else the
  invoker's linked member's team role.
- **Slow commands:** a command gets `INLINE_BUDGET` (2.2s) to answer inline.
  Past that the endpoint sends a deferred "thinking…" response and edits the
  answer in through the interaction's own webhook (`_follow_up`; no bot token
  needed, valid 15 minutes). An answer that turns out private (an error)
  deletes the public "thinking…" and goes out as a private follow-up. Cold
  reads of the game index (`/highs`, `/scores`, `/standings`' streaks) are the
  usual reason.
- **Attachments:** a handler can return `_files: [(name, bytes, mime)]`; the
  endpoint sends the reply as multipart with them attached, and the embed
  points at `attachment://name`. `/team shares` uses it.
- **Link buttons:** `_with_link_button` adds an "Open on nbn.today" button under
  any public embed that has a `url`.

**Commands** (`/help` lists them all, generated from the table):

- `/player stats|career|awards|ratings|contract|log` — fuzzy-resolved player.
  `stats` is season-by-season averages (mid-season trades join teams with `/`),
  `career` totals and averages, `awards` honors counted with their seasons
  (`_AWARD_ORDER`), `ratings` 2K attributes, `contract` each season's salary and
  tag from the bio (a trailing UFA/RFA line is the hold after the deal, and ends
  the table), `log` the last N games from `get_player_gamelog`.
- `/compare player1 player2 [season]` — per-game averages side by side.
- `/highs [stat] [player] [team] [season] [playoffs]` — top 10 single games from
  the `game_highs` index, the same ranking as `/stats/highs`.
- `/team roster|stats|ratings|picks|block|shares` — team defaults to yours.
  `roster` is the depth chart with this season's salaries and payroll
  (`_compute_team_salary_ex_holds`); starters are the saved rotation
  (`_starting_five`), the same pick as the team page and `/preview`. `stats` is a
  team-season's per-game stats with the record/seed header. `ratings` is the top
  8's average attributes and league rank. `picks` is `get_team_picks(claims=all)`,
  each pick's `leaves` description for the team when it has one, else its owner,
  protection, swap and notes. `block` is the trading block and motive.
  `shares` is a chart of the franchise share price — `market` (fair value plus
  mood, what `/finances` prices on), else `price` — from `fair-value-history`,
  drawn by `tweet_charts.draw`, for this season, 30 days or all-time.
- `/lineups team1 team2` — both starting fives, oriented away/home off their
  next game with a link to its `/preview`.
- `/h2h team1 team2`, `/playoff-series year team1 team2`, `/champions` — as
  before: the `h2h-*.csv` matrices, `playoff-brackets.csv` plus game scores and
  leaders from the raw playoff box scores, and `PLAYOFF_RESULT` in
  `standings-history.csv`.
- `/tonight` — `tonight.tonight()`, the same answer as the homepage graphic:
  times, records, the model's line, streams, one storyline per game.
- `/scores [date]` — `results_post.build_payload`, the same embed the nightly
  results post sends. Defaults to the latest date with box scores.
- `/standings [season]` — by seed, with games back; for the current season also
  each team's streak and playoff odds.
- `/leaders [stat] [season] [per_game] [playoffs] [team]` — top 10. Season
  defaults to the latest; `All-time` (value `all`) sums every season. Per game
  needs half the leader's games in a season (30% in the playoffs), or 150 games
  all-time (25 in the playoffs).
- `/odds [team]` — `playoff-odds.json`: both conferences, or one team's ladder
  from making the playoffs to the title, with the move since the last run.
- `/race [award]` — `award_race.current`, the `/awards/race` ladder.
- `/power-rankings` — the latest published edition's frozen `final` table.
- `/injuries [team]` — `injuries.json`.
- `/moves [team]` — the last 10 ledger entries, worded by `discord_notify._describe`
  (trades folded to one line by `_trade_line`).
- `/nbntv-schedule` — upcoming games flagged to be streamed.
- `/profile [user]`, and **NBN profile** on a user's right-click Apps menu — a
  member's team and GM record from `owner_stats.csv`.

**Economy + identity** (these write NB¥ / members.json):

- Members are linked to Discord via an optional `discord_id` field in
  `members.json`. `member_by_discord_id()` reverse-looks-up the signed invoker
  id (trustworthy) to a member.
- `/whoami` — (private) your Discord id + linked member.
- `/link member user` — (admin) set a member's `discord_id`. Authorized by
  `DISCORD_ADMIN_ID` env (bootstraps the first admin) OR an already-linked
  `admin`-role member (`_is_discord_admin`). One Discord id maps to one member.
- `/nbyen` — (private) your NB¥ from `member-balances.json`.
- `/nbyen-leaders` — net worth: liquid NB¥ + NBN Wall Street equity, via
  `invest.get_all_holdings()`.
- `/trades [member]` — per-stock realized + unrealized Wall Street P&L via
  `invest.compute_member_pnl()`. Defaults to the invoker.
- `/tip user amount [message]` — moves NB¥ via `tips.perform_tip()` (also behind
  `POST /api/tips`). Both parties must be linked; `message` shows for tips ≥ 25.
- `/mh2h @member1 @member2` — two members' all-time record against each other.
- `/card card` — post one of your trading cards, front and back, as a picture.
  The option autocompletes from the invoker's own binder only
  (`routers/card_discord.py`). The picture is a screenshot of the site's own
  card from `/cards/render/`, drawn once per copy and kept
  (`routers/card_image.py`: one browser at a time, capped like `lowprio`, none
  under 300 MB available).

## #roster-log mirror (`routers/roster_log_relay.py`)

The one place this service **reads** Discord. `#roster-log` is the committee's
list of changes still to be entered into the sheets and the site; a human used to
copy each message into it by hand from four channels. This polls those channels
(`GET /channels/{id}/messages?after=`, every 60s — REST reads don't need the
Message Content intent, and no gateway is involved) and reposts new **parent**
messages (`type` 0 and 19) verbatim via `discord_transport`'s shared queue.
Destination is `DISCORD_ROSTER_LOG_CHANNEL`; unset, the module never starts.

It **relays, it does not interpret** — no summarizing, no deciding whether a
message "is" a transaction. A human enters what the line says, and a wrong
paraphrase there is worse than a line that didn't need entering. Bot posts are
allowed per source (`SOURCES`): skipped on `#fa-news`, where our own FFA clock
posts aren't sheet changes, and relayed on `#roster-log-nbn-today`, which is
nothing but applied transactions — except the ones the submitter already
entered by hand, see below. Duplicates across sources are intended.

**Per-transaction opt-out.** `POST /api/transactions` takes
`relay_to_roster_log: bool = False`. `discord_notify.build_embed` stamps the
decision into that transaction's own embed footer (`NO_RELAY_MARKER`, "not
relayed to #roster-log") rather than a separate store this module would have to
query — the footer already travels with the exact message this module reads.
`_opted_out` checks it and `is_relayable` folds it in, so an opted-out
transaction is skipped the same way any non-relayable message is: cursor
advances past it, nothing sent. `_embed_text` never extracts the footer into
relayed text, so the marker can't leak into a message that *is* relayed.
Default is `False` because most transactions get typed into #roster-log by
hand while being worked — this exists for the "already logged, don't repeat
it" case, which is the exception, not the common path.

Four anti-dump gates, since the sources hold thousands of old messages:
seeding is silent (a new cursor starts at the newest id and relays nothing),
messages older than `MAX_AGE_HOURS` are skipped, the destination has a burst cap,
and each poll examines at most `MAX_PER_POLL` per source. **A refused send is a
throttle, not a drop** — unlike `discord_notify`, the cursor is not advanced past
a message that wasn't enqueued, so a clipped burst is relayed next cycle. Cursors
live in `roster-log-relay.json`; deleting it re-seeds (and relays nothing).

Because seeding skips history, carrying an older message across is deliberate and
manual: `GET /api/roster-log/candidates?source=…` lists what's there with the exact
text each would become, `POST /api/roster-log/relay` sends up to 25 named ids, and
`GET /api/roster-log/status` shows the cursors. All three are admin-only.

Each entry is posted as a **bare embed** — description and colour, no title,
source label, author or timestamp. Plain text ran consecutive entries together
and `#roster-log` is read as a checklist of separate things to enter, so the card
is a *boundary*, not a header; anything added to it is content the source message
didn't have. A transaction embed is laid out as bold headline, deal, seasons,
then the note (`_embed_text`). A two-way lists its seasons with no `$0` table
(`_contract_breakdown`), and ballot ids stay in the ledger (`_plain_note`,
same wording as the site's `nbn-data.js`). An image attachment is hung off the card as `image`, since a URL
inside an embed description is only a link.

Relayed text carries `allowed_mentions: {"parse": []}` — the team-role pings in
nearly every `#fa-news` signing still *render*, they just don't notify twice.
`tests/test_roster_log_relay.py` pins all of the above.

## Trade votes (`routers/trade_votes.py`)

A finalized trade posts to `#transactions` as a card: each asset on its own
line (players in bold) with its rating and what is left on its deal (and, with three or more teams,
the team it came from), a "Who won?" count, and buttons: one per team, Even, and My vote. Votes live in `trade-ballots.json`, keyed by ledger
id, with the trade as it stood that day, so later ratings never rewrite the card.

- **One vote per member**, by linked Discord account or on `nbn.today/trades/`,
  into the same record. Any member may vote, the trade's own teams included.
  Voting closes 30 days after the trade (`VOTE_DAYS`, counted from `opened_at`).
- **Discord shows counts, the site shows names** (decided 2026-12-28).
- **Your own vote shows in a private reply.** Everyone sees the same card, so it
  can't mark your pick. Voting on it, or clicking My vote (which changes
  nothing), answers with a message only you see: your pick locked in green, the
  other choices to switch to.
- Every vote then edits the post (`discord_transport.edit`), using the message id
  saved on delivery or from a click on the card. Never save the id from a click
  on the private reply: later edits would miss the card.
- **Team logos** (title, sides, buttons, bars) are the server's own emojis, read
  from what the tradeblock board saved (`tradeblock_board.saved_logos`). A team
  without one shows its abbreviation. The bars are emoji squares, not an image:
  a chart image would have to be redrawn and refetched on every vote.
- **#roster-log's copy** has no logos, bold names, votes, ratings or contracts. The relay drops the
  italic tail of each line, so anything the committee must enter (a pick's
  protection) belongs in the asset's name, never in `detail`.

**Older trades.** Before the buttons the league voted by reacting with a team's
logo, or ⚖️ for even. `import_trade_votes.py` reads those reactions once and saves them as votes
(`via: "reaction"`): run it, read the report, then run it with `--apply`. Its
docstring has the rules. A reaction from someone with no linked account only
adds to the count (`unlinked`). Never stores a Discord id.

`GET /api/trade-votes` is public; `PUT /api/trade-votes/{txn_id}` (`{choice}`)
needs a member token. Pinned by `tests/test_trade_votes.py`.

## Tradeblock board (`routers/tradeblock_board.py`)

One short message in `DISCORD_TRADEBLOCK_CHANNEL`, posted once and edited
in place from then on. Until 2026-12-31 it was reposted at 11am ET each day. It lists the five best players being shopped, the five best being listened
on (two a team at most in each), what the last four teams to change something
in the past week did, and who is buying, retooling and selling. Most GMs read it
on a phone, so it stays short: until 2026-12-30 it was an East and a West
message with every listing, about 170 lines.

Everything else is a tap away. Two dropdowns, East and West (Discord allows 25
choices in one), answer with a team's whole block (`team_card`: stance, every
player with position, OVR, salary and note, picks), shown only to whoever
picked. `/team block` gives the same card. **Update my block** opens
`/trade/#desk` on the clicker's own team, and **Full market** the trade hub.

- **It polls, nothing calls it.** Once a minute it rebuilds the board from the
  data files and edits a message only if it differs from what was last sent. So
  every path that changes a block, a roster, a rating or a pick is covered, and
  a new one needs no hook.
- **Edits are silent.** Discord doesn't notify or mark a channel unread for one.
  A big name gets his own post (below); anything smaller only shows on the board.
- **The bot doesn't pin it.** Pin it by hand; the same message is edited, so the
  pin lasts. Delete the message and a new one goes up at the next change, which
  has to be pinned again.
- **Latest changes** goes by `changed_at`, or the entry's date when it is older
  than that field. New listings are named, best two first; else the listings
  edited; else it says the team updated what it wants. Taking someone off isn't
  a change.
- **Unconfirmed players stay out of the top lists.** That is one whose team
  hasn't listed him, changed his stance or note, or pressed the nudge's Still
  available button in over two weeks. His team's card still shows him.
- **A player on no roster by that name isn't in the lists.** His team's card
  still shows him.
- **Team logos are the server's own emojis**, looked up once a day by name
  (`match_emojis`: "lakers", "LAL", "lakers_logo"). A team with no emoji so
  named shows without one, and the log says which.
- **Picks are checked against `/api/picks`.** A trade takes the picks a team
  no longer has a stake in off its block, off limits included
  (`players.drop_dealt_picks`). A draft or a ledger correction doesn't, so the
  board still leaves out any the team has no stake in. Off-limits assets never
  show.
- **The channel's old hand-typed posts** go with `clear_tradeblock_posts.py`,
  run once by hand. The first run only prints a plan; `--apply` lists on the
  site any player a GM posted who isn't there, drops picks no longer held, then
  deletes the posts. It never deletes the board or a pinned message. Its rules
  are in the docstring; it needs Manage Messages. Pinned by
  `tests/test_clear_tradeblock_posts.py`.
- **A card too long for Discord** shortens its notes, then drops them.
- After Discord refuses something it waits 15 minutes before trying again.

`tradeblock-board.json` holds the message ids and what each last said. Lose it
and a new board goes up beside the old one, which has to be deleted by hand. The
bot needs View Channel, Send Messages and Embed Links there. Pinned by
`tests/test_tradeblock_board.py`.

### Big names (`routers/tradeblock_alerts.py`)

A separate post in the same channel when a player rated 81 or better
(`MIN_OVR`) is newly listed, or goes from listening to being shopped. Each
player gets a card like the #fa-news ones (`fa_notify.news_card`: headshot,
position, age, OVR) with the stance, note, team's plan and salary, and one
button opens the team's roster page. It pings nobody, and is deleted after 24
hours, or as soon as none of its players is listed any more. Runs on the
board's thread, after the board.

- **A minute passes first** (`WAIT`), so a misclick undone at once is never
  announced. A note typed later is edited in. Everyone a team lists in that
  time goes in one post.
- **Once in 7 days and 3 times a season** per player and team (`REPEAT`,
  `PER_SEASON`), so relisting can't be used to bump him. Going from listening
  to shopped counts too; inside the 7 days it only edits the post that is up.
- **Taken off and put back within 12 hours** (`COMEBACK`), his post comes back
  for the rest of its 24 hours without counting again. Once per post, so it
  can't be used to bump him either.
- **Only a change under a day old counts** (`changed_at`), so a data file that
  fails to read for a minute can't announce the whole league again. The first
  run posts nothing.
- State is `tradeblock-alerts.json`. Pinned by `tests/test_tradeblock_alerts.py`.

### How-to (`routers/tradeblock_howto.py`)

One post that explains the channel, with links to `/trade` and the rosters. It
goes up once, the first minute after a deploy, and the bot pins it (it needs
Pin Messages there; refused, it tries again daily). The daily board never
replaces it. Change the wording in the module and the same post is edited; it
states the 11am post, `MIN_OVR` and the 2-week rule, so keep those true. State
is `tradeblock-howto.json`: delete it to have it posted afresh. Pinned by
`tests/test_tradeblock_howto.py`.

## Front office notifications (`routers/fo_*.py`)

A team's own feed in a private Discord thread, one per team, all under
`#fo-notifications` (`DISCORD_FO_CHANNEL`, which defaults to that channel; set
it to nothing to turn this off). Each team sets every option to Off, Post or Post + ping on `/teams/notifications/`.

| File | Holds |
|---|---|
| `fo_messages.py` | the options (`EVENTS`), their defaults, every message's wording, and the example the page shows. The example is built by the same function as the real message, so the two can't drift |
| `fo_notify.py` | settings, the outbox, the sending thread, `/api/fo-notifications` |
| `fo_channels.py` | making each team's thread and keeping the right people in it |
| `fo_hooks.py` | one function per place in the API that reports something |
| `fo_jobs.py` | reminders and daily digests, once a day from 9:30am ET |
| `fo_buttons.py` | clicks on Consent / Decline and Remove / Keep |

Files in the data directory: `fo-notifications.json` (what teams chose; a
missing option means its default), `fo-channels.json`, `fo-notify-state.json`,
`fo-notify-seen.json` (the daily jobs' baselines) and `fo-outbox/`. The outbox
carries its own `.gitignore`, so queued messages stay out of the data backup.

Rules that must hold:

- **A failed notification never fails the thing it reports.** Hooks are wrapped
  in `_safe`, and `emit` only writes a file. The ticker thread sends it.
- **Nothing sends unless `enable()` ran** (the server's lifespan and the two
  sweep scripts, on a real run) and the bot token is set. Tests import these
  routers and must not write to the live outbox.
- **The thread's members are the front office, nobody else.** Members with the
  team's role and a linked Discord are added; anyone who loses either is
  removed within a minute, and again just before each send. If Discord won't
  remove them, `held()` stops the team's messages until it does. The messages
  name offers and trade talks.
- **Someone who leaves a thread isn't dragged back.** "Add everyone again" on
  the settings page does that.
- `TRIAL` in `fo_channels.py` is empty since launch (2026-12-22). Naming members
  in it limits threads to them and holds the daily trade block inbox nudge.
- **`fo-channels.json` holds the thread ids.** Lose it and every team gets a
  second thread.
- **`rotation_gap` is said when a player leaves, the `lineup` job on game day.**
  `players._scrub_trading_block` is the one place every roster removal passes,
  so it calls `fo_hooks.left_roster`; the check runs on the ticker thread after
  the transaction lets go of `_txn_lock`, so an undone one says nothing. It goes
  to the inbox too, and saving coaching settings clears both.
- **`roster_minimum` is its own option because it pings by default.** Strike
  dates count from the day the team dropped under 14 (§ 2.1). `short_since`
  finds it in the cap history, then takes the exact day from the ledger, since
  the 23:40 UTC snapshot files an evening move a day late. The notice only
  warns: strikes are still given by hand.
- **A pending offer pauses the strike clock** (§ 2.1). `pending_spans` collects
  the days a team had an FA offer, waiver claim or offer sheet out for a
  standard contract, and `strike_clock` counts only the other days. An FA offer
  counts while it is submitted: not as a draft, and not after the PDC returns
  it. A decided offer still reads `submitted`, so its end is `archived_at`.
- **Opting in never posts a backlog.** The first look only takes a baseline.
- **Being in the thread isn't permission to click.** The Discord account must be
  linked to a member who holds that team's role, and the click acts for that
  team only. A click counts at once, and the message says so.
- **Pings name members, not `@here`**: linked holders of the team role, minus
  anyone switched off on the page.
- **The watchlist is private.** The log says it changed, not who is on it.
- Quiet hours (11pm to 8am ET) hold only messages that ping. `QUIET_EXEMPT`
  lists the ones that are useless in the morning.

To add an option: a message function and an `EVENTS` row in `fo_messages.py`,
then a hook or a daily job that calls `emit`. The page picks it up by itself.

The bot needs View Channel, Create Private Threads, Send Messages in Threads and
Embed Links in the parent channel. It doesn't need Manage Threads: the creator
of a private thread can remove its members (checked for real 2026-12-22). Not
used: the teams' own `#spurs-fo` channels, which the bot can't see. Pinned by `tests/test_fo_notify.py`.

## Twitch live status (`routers/stream_live.py`)

`GET /api/stream/live`, public, behind the homepage's live banner: whether
twitch.tv/nothingbutnet is live right now, with title, game and viewers. It
answers from an in-memory cache at most 60s old, so every visitor shares one
Helix call a minute.

- **It uses a client-credentials app token, not `TWITCH_REFRESH_TOKEN`.**
  `/helix/streams` needs no user consent, and refreshing the broadcaster's token
  from here would race `fetch_twitch_subs.py`, which rewrites it in `.env`
  after each run. `TWITCH_CLIENT_ID`/`TWITCH_CLIENT_SECRET` are all it reads.
- **Any failure reads as offline, with a 200**, and is cached like a success.
  No banner is harmless; a broken homepage or a false "LIVE" isn't.

Pinned by `tests/test_stream_live.py` (no network).

### Go-live post to #leaguetalk (`routers/stream_notify.py`)

Twitch EventSub pushes `stream.online` to `POST /api/twitch/eventsub` within
seconds of the stream starting; the banner above only learns of it when someone
loads the site. Two shapes, and nothing else in either:

- **Stream:** "🔴 NBN is live", then for each stream game (tip-off order) a
  line `@AWAY (W-L) at @HOME (W-L)` — role tags, records off
  `standings-history.csv`, so going into the game. Only those roles ping;
  unreadable standings drop the records, not the post.
- **Box scores:** "🔴 Box Scores live @here", the header alone: no game, no
  team named or tagged. `allowed_mentions` is `{"parse": ["everyone"]}`, which
  is what lets `@here` notify whoever's online; the bot needs "Mention
  @everyone, @here, and All Roles" in #leaguetalk or `@here` stays text.

(The posts once carried a random-player or front-office joke line under each
game, and box scores one random game; both were taken out on request.)

"live" links to nbn.today, as `[live](<https://nbn.today>)`: the angle
brackets stop Discord adding the site's generic preview card. The night is the date the stream started in league time, less
`NIGHT_ROLLOVER_HOURS` (6), so a box-score stream past midnight stays with its
games (`night_of`). Every game that date counts, played or not: streams happen
on their date, while a day is marked done late or never and box scores land
over the next days, so "unplayed" said nothing about tonight. (The earliest-
unplayed rule once called a game night's stream the previous day's box scores,
because that day was never marked done.) Only a date with no games, a catch-up
stream, falls back to the earliest date in the last week with a game not yet
played. An unreadable schedule posts "NBN is live" with no pings.

- **The post opens with the server's `:minionannouncement:`**, hardcoded as
  `<:minionannouncement:1564839468823744572>` (`LIVE_EMOJI`): a bot's bare
  `:name:` stays text. `DISCORD_LIVE_EMOJI` overrides it in the same `<:name:id>`
  form (send `\:name:` in Discord to get one).
- **Every request is HMAC-verified** against `TWITCH_EVENTSUB_SECRET` and
  refused when over 10 minutes old. Unset, the endpoint 403s everything.
  `DISCORD_LEAGUETALK_CHANNEL` unset, nothing posts.
- **One post per stream, never a restart.** `stream.offline` is subscribed
  too and stamped in `stream-announce.json`: a stream back within
  `RESTART_GRACE_MINUTES` (30) of going offline, as the same kind of post as
  the last, is a restart and posts nothing; later is a new stream. A change of
  kind is never a restart, since the box scores go live minutes after the game
  stream ends. With no offline notice after the last post,
  the fallback is nothing within `RESTART_GAP_HOURS` (12). A redelivered
  message id is dropped; a stream that began over 15 minutes before we hear of
  it, or a rerun, isn't announced.
- **The streamer's titles name the night and the game** — "NBN 10/29: MEM @
  POR", "NBN 10/29: Box Scores" (`parse_title`). The title's date is the night
  (year: whichever is nearest the stream's start), and the `AWAY @ HOME` games
  it names (`@`, `at` or `vs`; both sides real teams, `TEAM_ALIASES` for GS,
  NO, SA…) are the stream games, flagged on the schedule or not; one the
  schedule doesn't have that night is logged and posted anyway. A typo'd or
  missing matchup falls back to the schedule's flags for that night.
- **The title says which stream it is.** On each go-live the channel's title
  is read from Helix `/channels` (current as soon as it's set, unlike
  `/streams`; `fetch_title`, app token as above). A title matching
  `BOX_TITLE_RE` ("box score(s)", any case) is the box-score post; any other title is the stream post,
  outright: the schedule only fills in the matchups and pings, and a night with
  no stream game found posts "NBN is live" with none rather than box scores. If the title can't be read, the fallback is
  the night: once it has had its stream post (`stream_day`), any later stream
  that night is box scores, since the stream games have no box score yet and
  would still read as unplayed. Under that fallback only, a game stream that
  drops and comes back reads as the box scores.
- **Subscribing is a one-off**, after deploying with the secret set:
  `set -a && source .env && set +a && venv/bin/python subscribe_twitch_eventsub.py create`,
  then `list` should show `stream.online` and `stream.offline` both `enabled`.
  Re-running `create` is safe (an existing type is a 409, left alone). A
  revocation is logged at WARNING.

Pinned by `tests/test_stream_notify.py` (no network).
