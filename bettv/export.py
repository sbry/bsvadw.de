"""Build the static JSON document served by the dumb web server."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta, timezone

from .db import utcnow
from .parsers import is_cup_league_name
from .projections import DEFAULT_BASE, build_projections, build_recent_players

logger = logging.getLogger(__name__)

EXPORT_FILENAME = "bettv.json"
SCHEMA_VERSION = 1
RECENT_GAME_HOURS = 48


def _row_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def build_payload(
    conn: sqlite3.Connection,
    club_id: int,
    generated_at: Optional[str] = None,
    projection_base: int = DEFAULT_BASE,
) -> Dict[str, Any]:
    generated_at = generated_at or utcnow()
    team_rows = conn.execute("SELECT * FROM teams ORDER BY is_own_club DESC, league_name, name").fetchall()
    teams = []
    team_league_names = {}
    own_team_ids = []
    seasons = set()
    for row in team_rows:
        # League-only scope: cup competitions are not crawled or exported for now.
        if is_cup_league_name(row["league_name"]):
            continue
        item = {
            "id": row["team_id"],
            "name": row["name"],
            "schedule_name": row["schedule_name"],
            "league_id": row["league_id"],
            "league_name": row["league_name"],
            "season": row["season"],
            "is_own": bool(row["is_own_club"]),
            "withdrawn": bool(row["withdrawn"]),
            "parent_team_id": None,
        }
        teams.append(item)
        team_league_names[item["id"]] = item["league_name"] or ""
        if item["is_own"]:
            own_team_ids.append(item["id"])
            if item["season"]:
                seasons.add(item["season"])
    season = max(seasons) if seasons else None
    own_set = set(own_team_ids)

    # Cup teams share the squad name of their league team; link them so the site can show
    # cup fixtures in the main team's game and player views instead of as separate teams.
    main_team_by_name = {}
    for item in teams:
        league_name = (item["league_name"] or "").lower()
        if item["is_own"] and not league_name.startswith("pokal"):
            main_team_by_name[(item["name"], item["season"])] = item["id"]
    for item in teams:
        league_name = (item["league_name"] or "").lower()
        if item["is_own"] and league_name.startswith("pokal"):
            item["parent_team_id"] = main_team_by_name.get((item["name"], item["season"]))

    roster_team_ids: Dict[int, set] = {}
    for row in conn.execute("SELECT player_id, team_id FROM team_roster").fetchall():
        if row["team_id"] in team_league_names:
            roster_team_ids.setdefault(row["player_id"], set()).add(row["team_id"])

    player_rows = conn.execute(
        "SELECT * FROM players ORDER BY club_id IS NULL, display_name"
    ).fetchall()
    players = []
    player_map: Dict[int, Dict[str, Any]] = {}
    own_player_ids = set()
    for row in player_rows:
        team_ids = set(roster_team_ids.get(row["player_id"], set()))
        if row["team_id"] in team_league_names:
            team_ids.add(row["team_id"])
        team_ids = sorted(team_ids)
        # A player's roster team is more meaningful than the cup/guest team of their
        # most recently parsed match. Prefer a non-cup own team as the primary team.
        non_cup_own = [
            tid for tid in team_ids
            if tid in own_set and not team_league_names.get(tid, "").lower().startswith("pokal")
        ]
        if non_cup_own:
            primary_team_id = min(non_cup_own)
        elif row["team_id"] is not None:
            primary_team_id = row["team_id"]
        else:
            primary_team_id = team_ids[0] if team_ids else None
        is_own = row["club_id"] == club_id and any(tid in own_set for tid in team_ids)
        player = {
            "id": row["player_id"],
            "team_id": primary_team_id,
            "team_ids": team_ids,
            "is_own": is_own,
            "current_lpz": row["current_lpz"],
            "last_updated": row["last_updated"],
            "is_synthetic": bool(row["is_synthetic"]),
        }
        players.append(player)
        player_map[row["player_id"]] = player
        if is_own:
            own_player_ids.add(row["player_id"])

    own_team_sql = "SELECT team_id FROM teams WHERE is_own_club = 1 AND LOWER(COALESCE(league_name, '')) NOT LIKE 'pokal%'"
    game_rows = conn.execute(
        f"""
        SELECT * FROM team_games
        WHERE home_team_id IN ({own_team_sql})
           OR away_team_id IN ({own_team_sql})
        ORDER BY game_date, game_id
        """
    ).fetchall()
    match_rows = conn.execute(
        f"""
        SELECT m.* FROM matches m
        JOIN team_games g ON g.game_id = m.game_id
        WHERE g.home_team_id IN ({own_team_sql})
           OR g.away_team_id IN ({own_team_sql})
        ORDER BY m.game_id, m.ordinal
        """
    ).fetchall()
    matches_by_game: Dict[int, List[Dict[str, Any]]] = {}
    for row in match_rows:
        home_players = []
        for pid in (row["home_player1_id"], row["home_player2_id"]):
            if pid is not None and pid in player_map:
                home_players.append({"id": pid})
        away_players = []
        for pid in (row["away_player1_id"], row["away_player2_id"]):
            if pid is not None and pid in player_map:
                away_players.append({"id": pid})
        matches_by_game.setdefault(row["game_id"], []).append(
            {
                "ordinal": row["ordinal"],
                "type": row["match_type"],
                "home_code": row["home_code"],
                "away_code": row["away_code"],
                "home_players": home_players,
                "away_players": away_players,
                "home_lpz": row["home_lpz"],
                "away_lpz": row["away_lpz"],
                "home_sets": row["home_sets"],
                "away_sets": row["away_sets"],
                "home_points": row["home_points"],
                "away_points": row["away_points"],
                "set_scores": row["set_scores"],
                "is_walkover": bool(row["is_walkover"]),
            }
        )

    games = []
    for row in game_rows:
        if row["home_team_id"] not in own_set and row["away_team_id"] not in own_set:
            continue
        # The source represents a cup bye as a fixture against team 0 ("Freilos").
        if row["home_team_id"] == 0 or row["away_team_id"] == 0:
            continue
        games.append(
            {
                "id": row["game_id"],
                "league_id": row["league_id"],
                "league_name": row["league_name"],
                "season": row["season"],
                "round": row["round"],
                "game_no": row["game_no"],
                "date": row["game_date"],
                "home_team_id": row["home_team_id"],
                "away_team_id": row["away_team_id"],
                "home_score": row["home_score"],
                "away_score": row["away_score"],
                "result_text": row["result_text"],
                "venue": row["venue"],
                "source_url": row["source_url"],
                "matches_scraped": bool(row["matches_scraped"]),
                "last_checked": row["last_checked"],
                "matches": matches_by_game.get(row["game_id"], []),
            }
        )

    recent_cutoff_dt = (
        datetime.fromisoformat(generated_at.replace("Z", "+00:00")).astimezone(timezone.utc)
        - timedelta(hours=RECENT_GAME_HOURS)
    ).replace(microsecond=0)
    recent_cutoff = recent_cutoff_dt.isoformat().replace("+00:00", "Z")
    # game_date is stored as a naive local datetime; use the same naive cutoff as fallback
    # for completed games that predate the completed_observed_at column.
    recent_cutoff_local = recent_cutoff_dt.replace(tzinfo=None).isoformat()
    recent_rows = conn.execute(
        f"""
        SELECT * FROM team_games
        WHERE home_score IS NOT NULL AND away_score IS NOT NULL
          AND (
                (completed_observed_at IS NOT NULL AND completed_observed_at >= ?)
             OR (completed_observed_at IS NULL AND game_date >= ?)
              )
          AND (home_team_id IN ({own_team_sql})
               OR away_team_id IN ({own_team_sql}))
        ORDER BY COALESCE(completed_observed_at, game_date) DESC, game_id DESC
        """,
        (recent_cutoff, recent_cutoff_local),
    ).fetchall()
    recent_games = []
    for row in recent_rows:
        if row["home_team_id"] == 0 or row["away_team_id"] == 0:
            continue
        home_own = row["home_team_id"] in own_set
        away_own = row["away_team_id"] in own_set
        own_players: List[Dict[str, Any]] = []
        seen_players = set()
        for match in conn.execute(
            "SELECT home_player1_id, away_player1_id, home_code, away_code FROM matches "
            "WHERE game_id = ? AND match_type = 'singles' AND is_walkover = 0 ORDER BY ordinal",
            (row["game_id"],),
        ).fetchall():
            entries = []
            if home_own:
                entries.append((match["home_player1_id"], match["home_code"]))
            if away_own:
                entries.append((match["away_player1_id"], match["away_code"]))
            for pid, position in entries:
                if pid is None or pid in seen_players or pid not in player_map:
                    continue
                seen_players.add(pid)
                own_players.append({"id": pid, "position": position})
        recent_games.append(
            {
                "id": row["game_id"],
                "date": row["game_date"],
                "league_name": row["league_name"],
                "round": row["round"],
                "home_team_id": row["home_team_id"],
                "away_team_id": row["away_team_id"],
                "home_score": row["home_score"],
                "away_score": row["away_score"],
                "source_url": row["source_url"],
                "completed_observed_at": row["completed_observed_at"] or row["game_date"],
                "players": own_players,
            }
        )

    history_rows = conn.execute(
        f"""
        SELECT h.player_id, h.lpz, h.observed_at
        FROM lpz_history h
        JOIN players p ON p.player_id = h.player_id
        WHERE p.club_id = ?
          AND p.team_id IN ({own_team_sql})
        ORDER BY h.player_id, h.observed_at
        """,
        (club_id,),
    ).fetchall()
    lpz_history = [
        {"player_id": row["player_id"], "lpz": row["lpz"], "observed_at": row["observed_at"]}
        for row in history_rows
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "source": "bettv.tischtennislive.de",
        "club_id": club_id,
        "generated_at": generated_at,
        "season": season,
        "seasons": sorted(seasons),
        "own_team_ids": own_team_ids,
        "teams": teams,
        "players": players,
        "games": games,
        "lpz_history": lpz_history,
        "projection_base": projection_base,
        "projections": build_projections(conn, club_id, projection_base),
        "recent_players": build_recent_players(conn, recent_rows, own_set, projection_base),
        "recent_games": recent_games,
    }


def write_export(
    conn: sqlite3.Connection,
    club_id: int,
    public_dir: Path,
    projection_base: int = DEFAULT_BASE,
) -> Path:
    public_dir.mkdir(parents=True, exist_ok=True)
    payload = build_payload(conn, club_id, projection_base=projection_base)
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=False).encode("utf-8")
    target = public_dir / EXPORT_FILENAME
    tmp = public_dir / (EXPORT_FILENAME + ".tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)
    digest = hashlib.sha256(data).hexdigest()[:16]
    logger.info(
        "Exported %s (%d bytes, %d teams, %d players, %d games, sha256 %s)",
        target, len(data), len(payload["teams"]), len(payload["players"]), len(payload["games"]), digest,
    )
    return target
