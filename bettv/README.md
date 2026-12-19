# BETTV results & LivePZ sync

A small, self-contained daily job for the BSV AdW table-tennis site. It runs on a host
with Python and SQLite, scrapes only the club's own teams from
`bettv.tischtennislive.de`, and uploads one static JSON file to the web host.

```
runner host (daily)                              dumb web host
┌──────────────────────────────┐   FTPS   ┌───────────────────────────────┐
│ python -m bettv run          │ ───────► │ /html/bettv-data/bettv.json   │
│  ├─ SQLite (persistent)      │          │ /lpz/  (existing calculator)  │
│  ├─ incremental scraper      │          └───────────────────────────────┘
│  └─ bettv.json export        │                        │
└──────────────────────────────┘                        ▼
                                          /lpz fetches JSON client-side
```

The web server needs **no database, no PHP endpoint and no cron job** for this feature:
it only serves static files. The SQLite database and all credentials stay on the runner
host.

## What is stored

SQLite tables follow `bettv-incremental.md`, with a few additions needed for idempotent
incremental runs and LPZ history:

- `teams` – own teams and opponents seen in schedules, with league/season and withdrawal flag.
  In the JSON export, cup teams carry `parent_team_id` pointing at the main squad so the site
  can merge cup fixtures into the team and player views.
- `players` – native BETTV PlayerID where available; deterministic negative IDs only for
  players that BETTV exposes without an ID. Current LivePZ is stored here.
- `team_games` – all fixtures of BSV teams, including `season` and `round`
  (`1` = Vorrunde, `2` = Rückrunde/Winter-Saison). Cup XML `Runde` values are cup rounds,
  so the displayed round label follows the club-wide Spielplan grouping.
  `matches_scraped` and `last_checked` drive incremental report fetches;
  `completed_observed_at` records when a new result was first seen and drives the 48-hour
  recent-games window. Cup byes against team 0 ("Freilos") are omitted from the JSON export.
- `matches` – individual singles/doubles, including set scores, match-time LPZ snapshots
  (`home_lpz`/`away_lpz`; for doubles the sum of known pair LPZ) and walkover flag.
- `lpz_history` – a point is appended whenever a player's observed LPZ changes.
- `lpz_pending` – own singles participants whose newly entered match report is not yet
  reflected in BETTV's official LPZ. Cleared automatically once the official value catches up.
- `team_roster`, `league_rounds`, `league_lpz`, `run_log` – roster cache, "round not
  published yet" cache, league ranking cache and run history.
- `league_sync_state` – per-league hash of the club-wide Spielplan rows, plus schedule and
  detail-refresh timestamps used for incremental gating.

**Scope:** league games only. Cup competitions (`Pokal ...`) are skipped during team
discovery and crawling and are excluded from the JSON export, projections and recent-game
presets.

The exported `bettv.json` contains `teams`, anonymised `players` (IDs, teams and LPZ only —
no names or profile URLs), `games` with nested IDs-only `matches`, `own_team_ids`, `season`,
`seasons`, `generated_at`, `lpz_history`, `projection_base`, `projections`, `recent_players`
(calculator presets for own singles positions from the last 48 hours) and `recent_games`
(completed within the last 48 hours, with own lineup positions such as `E1`).

## Incremental behaviour

The schedule is the cheap source of truth. A daily run always checks it, but only crawls
details when something actually changed:

1. Read the club overview page → current own teams and season.
2. Fetch the **club-wide Spielplan** for the current `Saison`, once for `Runde=1` and once
   for `Runde=2` (two requests for all BSV teams together). The rows are grouped by league
   and hashed per league in `league_sync_state`. This detects new fixtures, new results,
   score corrections and fixture changes without touching 17 league endpoints.
3. Only for a league whose club-wide hash changed, fetch its detailed per-league
   Spielplan XML for rounds 1 and 2 and apply it. Rounds that reply "not yet available"
   are skipped for `BETTV_ROUND_RETRY_DAYS` (default 7). The detailed XML must match the
   club-wide rows (game IDs, dates, scores); if it lags behind, the change is not marked
   applied and is retried on the next run.
4. A league gets its **detail refresh** (LivePZ ranking, own-team rosters and pending match
   reports) only when:
   - its club-wide schedule hash changed,
   - the club-wide or detailed schedule fetch had errors,
   - it has a completed report that has not been parsed yet (for example after a failed
     earlier fetch or a corrected final score), or
   - the optional idle refresh interval (`BETTV_IDLE_REFRESH_DAYS`) elapsed.
5. Unchanged leagues skip league XML, LivePZ, team pages and match reports entirely.
6. Regenerate `public/bettv.json` atomically.
7. Upload it over FTPS as `<BETTV_REMOTE_DIR>/bettv.json` (default `/html/bettv-data`).

TischtennisLive sends no `ETag`/`Last-Modified` validators, so the club overview and two
club-wide round pages must still be read to notice new games. On the current data an
unchanged run therefore makes **3 requests** (club page + `Runde=1` + `Runde=2`) and takes
about a second, with zero league XML, LivePZ, roster or report requests. The first run after
upgrading an older database performs one full refresh to establish the per-league hashes
and timestamps.

`BETTV_RECHECK_DAYS` defaults to `0`: successful reports are not periodically re-fetched.
Set it to a positive number if you also want old reports rechecked on that interval (it
forces a detail refresh for the affected leagues). `BETTV_IDLE_REFRESH_DAYS` also defaults
to `0`; set e.g. `30` to refresh LPZ/rosters even during long idle periods without new
results.

Opponent ratings come from the league LivePZ ranking, not from one request per opponent
profile. Detail refreshes use each team's `Page=Gesamt` view for consistent current LPZ
values and try the Rückrunde LivePZ ranking (`L4P=2`) first, then Vorrunde (`L4P=1`), then
the default view. This makes the Vorrunde → Winter-Saison transition automatic. HTTP
requests are serial, throttled and retried with backoff. A file lock prevents two daily
runs from overlapping.

## Install

On the runner host (the existing `bsvadw.de/python-venv` already works):

```bash
cd /path/to/bsvadw.de
./python-venv/bin/pip install -r bettv/requirements.txt
cp bettv/.env.example .env   # if .env does not exist; add the real FTPS_URL
```

`.env` is loaded from the repository root (and also from the current working directory).
Only `FTPS_URL` is required for uploading; everything else has defaults.

## Usage

```bash
# Everything: scrape, export, upload (daily cron command)
./python-venv/bin/python -m bettv run

# Local dry run without FTPS upload
./python-venv/bin/python -m bettv run --no-upload

# Individual steps
./python-venv/bin/python -m bettv scrape
./python-venv/bin/python -m bettv export
./python-venv/bin/python -m bettv publish
./python-venv/bin/python -m bettv status

# Debug one league only (L2P), optionally limit report fetches
./python-venv/bin/python -m bettv scrape --only-league 21917 --max-reports 1
```

The first full run is the only expensive one: it fetches every completed BSV report
available at that time. Later runs only fetch new schedules, current rosters/LPZ and new
reports.

Exit codes: `0` success, `1` partial/failed scrape (data that was fetched is still exported
and uploaded; errors are logged), `75` another run is already active.

## Scheduling

The wrapper `cron_bettv.sh` sets the working directory, picks
`BETTV_PYTHON`/`python-venv/bin/python`/`python3`, appends output to
`BETTV_DATA_DIR/run.log` (default `bettv-data/run.log`) and exits with the job's status.

```cron
# Daily BETTV results + LivePZ sync at 05:17
17 5 * * * /path/to/bsvadw.de/cron_bettv.sh
```

For systemd, use a one-shot service calling the same command and a timer:

```ini
# /etc/systemd/system/bsvadw-bettv.service
[Service]
Type=oneshot
WorkingDirectory=/path/to/bsvadw.de
ExecStart=/path/to/bsvadw.de/python-venv/bin/python -m bettv run
User=justin
```

```ini
# /etc/systemd/system/bsvadw-bettv.timer
[Timer]
OnCalendar=*-*-* 05:17:00
Persistent=true

[Install]
WantedBy=timers.target
```

Then `systemctl enable --now bsvadw-bettv.timer`.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `FTPS_URL` | – | `ftps://user:password@host:port`; required to upload |
| `BETTV_DATA_DIR` | `<repo>/bettv-data` | SQLite DB, lock, log and local export root |
| `BETTV_DB_PATH` | `<data>/bettv.sqlite3` | exact SQLite path |
| `BETTV_PUBLIC_DIR` | `<data>/public` | local export directory |
| `BETTV_REMOTE_DIR` | `/html/bettv-data` | remote directory, relative to FTP root |
| `BETTV_CLUB_ID` | `1198` | BSV AdW club ID (`L2P`) |
| `BETTV_SPORTART` | `96` | Tischtennis sport type |
| `BETTV_RECHECK_DAYS` | `0` | re-fetch parsed reports after this many days (`0` = never) |
| `BETTV_IDLE_REFRESH_DAYS` | `0` | refresh LPZ/rosters even without schedule changes after this many days (`0` = never) |
| `BETTV_LPZ_BASE` | `16` | base value in the provisional LivePZ formula |
| `BETTV_ROUND_RETRY_DAYS` | `7` | retry unpublished schedule rounds after this many days |
| `BETTV_HTTP_TIMEOUT` | `60` | HTTP timeout in seconds |
| `BETTV_HTTP_RETRIES` | `3` | attempts per request |
| `BETTV_HTTP_DELAY` | `0.3` | minimum seconds between requests |
| `BETTV_USER_AGENT` | descriptive UA | HTTP User-Agent |

## Provisional LPZ projections

BETTV accepts match reports quickly but recomputes the official LivePZ only once or twice
a day. During that window the scraper computes a clearly marked provisional LPZ using the
same formula as `/lpz` (`site/components/lpz.js`):

```
p = 1 / (1 + 10 ** ((opponent_lpz - my_lpz) / 150))
win:  +Math.round((1 - p) * base)
loss: -Math.round(p * base)
```

- Base defaults to `16` (`BETTV_LPZ_BASE`).
- Only singles are projected; doubles are ignored.
- Multiple singles in one team match use the player's starting LPZ for that match day.
- Multiple pending match days are processed chronologically.
- When a new report is parsed, the player's pre-refresh official LPZ is compared with the
  freshly fetched `Page=Gesamt` LPZ. If BETTV already computed the game, no projection is
  kept; otherwise `lpz_pending` rows are stored and exported under `projections`.
- On subsequent unchanged runs, a league with pending projections refreshes only its own
  team roster pages (no full LPZ/ranking/report refresh). As soon as the fresh official LPZ
  equals the projected value, the corresponding pending rows are removed automatically.
  A diverging official value clears the projection for that player.
- Each projection game exports `position` (own lineup code), `starting_lpz`, `delta`,
  `projected_lpz` and `encounters` (`opponent_position`, `opponent_lpz`, `win`) so the
  `/lpz` calculator can prefill its form.
- Privacy: public JSON and website never expose player or opponent names, profile URLs or
  player links. Players are identified by team name and lineup position (`E1`, `E2`, ...);
  opponent players are shown by their position code (`Gegner E1`). Only team names remain.

## Web side

- There is intentionally **no public `/bettv` page** at the moment. The exported
  `/bettv-data/bettv.json` is consumed only by the existing `/lpz` calculator; the former
  dashboard route and its navigation entry were removed.
- `site/components/lpz.js`: on `/lpz`, the "Meine LPZ" control is adaptive. When there are
  pending projections or matches from the last 48 hours to choose from, it becomes an
  **Aktuell** button showing the current LPZ; clicking it opens the position selector.
  With no eligible games it stays a plain integer input.
  The selector has two groups: teams with pending projections and teams from matches in the
  last 48 hours. Options are labelled `Team · E1`, `Team · E2`, etc.; no names are shown.
  Selecting a position fills the starting LPZ, **all** its relevant singles as encounter
  rows (opponent position code, opponent LPZ, win/loss) and resets the base to 16, so the
  calculator immediately shows the result. Pending entries take precedence when a position
  appears in both groups. If an opponent has no published LPZ, the encounter is still
  included with the same rounded placeholder a manual entry gets, marked "LPZ unbekannt"
  with a note to check it. Manual editing remains available.
- For recent cup matches where cross-league opponents lack a league-ranking LPZ, the scraper
  reads the opponent's current LivePZ from their BETTV player profile and fills the match
  snapshots. Players with no published LPZ are still selectable; the calculator notes that
  no opponent LPZ is available for that encounter.
- `site/package.json` build sync uses `rsync --delete --exclude bettv-data`, so rebuilding
  the site can never delete the daily upload directory. A normal `sync.py push` does not
  delete remote files either.
- The uploaded data directory is independent of the Next.js export. Rebuilding the site is
  only needed when the page code changes, not for daily data updates.
- No local sample JSON is committed. `npm run dev` creates the ignored symlink
  `site/public/bettv-data -> ../../bettv-data/public` so the dev server serves the current
  export. `npm run build` removes that link first, so daily data is never baked into the
  static export or production bundle.

## Tests

```bash
./python-venv/bin/python -m unittest discover -s bettv/tests -v
```

Fixtures under `bettv/tests/fixtures/` are public BETTV pages captured for deterministic
parser and end-to-end tests.
