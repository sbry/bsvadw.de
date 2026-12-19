"""SQLite schema and small persistence helpers."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

SCHEMA_VERSION = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    team_id INTEGER PRIMARY KEY,
    club_id INTEGER,
    name TEXT NOT NULL,
    schedule_name TEXT,
    league_id INTEGER,
    league_name TEXT,
    season TEXT,
    is_own_club INTEGER NOT NULL DEFAULT 0,
    withdrawn INTEGER NOT NULL DEFAULT 0,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS players (
    player_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    display_name TEXT NOT NULL,
    team_id INTEGER,
    club_id INTEGER,
    current_lpz INTEGER,
    last_updated TEXT,
    is_synthetic INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS team_roster (
    team_id INTEGER NOT NULL REFERENCES teams(team_id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(player_id) ON DELETE CASCADE,
    position TEXT,
    lpz INTEGER,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (team_id, player_id)
);

CREATE TABLE IF NOT EXISTS team_games (
    game_id INTEGER PRIMARY KEY,
    league_id INTEGER,
    league_name TEXT,
    season TEXT,
    round INTEGER,
    game_no INTEGER,
    game_date TEXT NOT NULL,
    home_team_id INTEGER NOT NULL REFERENCES teams(team_id),
    away_team_id INTEGER NOT NULL REFERENCES teams(team_id),
    home_score INTEGER,
    away_score INTEGER,
    result_text TEXT,
    venue TEXT,
    source_url TEXT,
    matches_scraped INTEGER NOT NULL DEFAULT 0,
    last_checked TEXT,
    last_seen_at TEXT NOT NULL,
    completed_observed_at TEXT
);

CREATE TABLE IF NOT EXISTS matches (
    match_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL REFERENCES team_games(game_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    match_type TEXT NOT NULL CHECK(match_type IN ('singles', 'doubles')),
    home_code TEXT,
    away_code TEXT,
    home_player1_id INTEGER REFERENCES players(player_id),
    home_player2_id INTEGER REFERENCES players(player_id),
    away_player1_id INTEGER REFERENCES players(player_id),
    away_player2_id INTEGER REFERENCES players(player_id),
    home_lpz INTEGER,
    away_lpz INTEGER,
    home_sets INTEGER,
    away_sets INTEGER,
    home_points INTEGER,
    away_points INTEGER,
    set_scores TEXT,
    is_walkover INTEGER NOT NULL DEFAULT 0,
    UNIQUE(game_id, ordinal)
);

CREATE TABLE IF NOT EXISTS lpz_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(player_id) ON DELETE CASCADE,
    lpz INTEGER NOT NULL,
    source TEXT NOT NULL,
    observed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lpz_history_player ON lpz_history(player_id, observed_at);

CREATE TABLE IF NOT EXISTS league_rounds (
    league_id INTEGER NOT NULL,
    round INTEGER NOT NULL,
    available INTEGER NOT NULL,
    last_checked TEXT NOT NULL,
    PRIMARY KEY (league_id, round)
);

CREATE TABLE IF NOT EXISTS league_lpz (
    league_id INTEGER NOT NULL,
    player_key TEXT NOT NULL,
    player_name TEXT NOT NULL,
    verein TEXT,
    team TEXT,
    lpz INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (league_id, player_key)
);

CREATE TABLE IF NOT EXISTS lpz_pending (
    game_id INTEGER NOT NULL REFERENCES team_games(game_id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(player_id) ON DELETE CASCADE,
    team_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (game_id, player_id)
);

CREATE TABLE IF NOT EXISTS league_sync_state (
    league_id INTEGER PRIMARY KEY,
    schedule_hash TEXT,
    schedule_checked_at TEXT,
    schedule_changed_at TEXT,
    detail_refreshed_at TEXT
);

CREATE TABLE IF NOT EXISTS run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    stats_json TEXT,
    error_text TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1, 2, 3, 4, SCHEMA_VERSION):
        raise RuntimeError(
            f"Unsupported database schema version {version}; expected {SCHEMA_VERSION}"
        )
    conn.executescript(SCHEMA)
    team_game_columns = {row[1] for row in conn.execute("PRAGMA table_info(team_games)").fetchall()}
    if "round" not in team_game_columns:
        conn.execute("ALTER TABLE team_games ADD COLUMN round INTEGER")
    if "completed_observed_at" not in team_game_columns:
        conn.execute("ALTER TABLE team_games ADD COLUMN completed_observed_at TEXT")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def latest_lpz(conn: sqlite3.Connection, player_id: int) -> Optional[int]:
    row = conn.execute(
        "SELECT lpz FROM lpz_history WHERE player_id = ? ORDER BY id DESC LIMIT 1",
        (player_id,),
    ).fetchone()
    return int(row["lpz"]) if row else None


def record_lpz(
    conn: sqlite3.Connection,
    player_id: int,
    lpz: Optional[int],
    source: str,
    observed_at: str,
) -> bool:
    """Record an LPZ change. Returns True when a new history point was stored."""
    if lpz is None:
        return False
    if latest_lpz(conn, player_id) == lpz:
        return False
    conn.execute(
        "INSERT INTO lpz_history (player_id, lpz, source, observed_at) VALUES (?, ?, ?, ?)",
        (player_id, int(lpz), source, observed_at),
    )
    return True
