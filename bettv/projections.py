"""Projected LivePZ values for matches entered before BETTV updates its ratings.

Formula mirrors site/components/lpz.js:
    p = 1 / (1 + 10 ** ((opponent_lpz - my_lpz) / 150))
    win:  +Math.round((1 - p) * base)
    loss: -Math.round(p * base)
Singles of one team match all use the player's starting LPZ for that match day.
"""
from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BASE = 16


def js_round(value: float) -> int:
    """Replicate JavaScript Math.round for the non-negative rounding inputs used here."""
    return int(math.floor(value + 0.5))


def encounter_probability(my_lpz: float, opponent_lpz: float) -> float:
    exponent = (opponent_lpz - my_lpz) / 150.0
    return 1.0 / (1.0 + 10.0 ** exponent)


def encounter_delta(my_lpz: float, opponent_lpz: float, won: bool, base: int = DEFAULT_BASE) -> int:
    probability = encounter_probability(my_lpz, opponent_lpz)
    if won:
        return js_round((1.0 - probability) * base)
    return -js_round(probability * base)


def _pending_rows(conn: sqlite3.Connection, league_id: Optional[int] = None, player_id: Optional[int] = None) -> List[sqlite3.Row]:
    params: List[Any] = []
    filters: List[str] = []
    if league_id is not None:
        filters.append("g.league_id = ?")
        params.append(league_id)
    if player_id is not None:
        filters.append("p.player_id = ?")
        params.append(player_id)
    filters.insert(0, "LOWER(COALESCE(g.league_name, '')) NOT LIKE 'pokal%'")
    where = "WHERE " + " AND ".join(filters)
    return conn.execute(
        f"""
        SELECT p.game_id, p.player_id, p.team_id, p.created_at,
               g.game_date, g.league_id, g.league_name, g.round,
               g.home_team_id, g.away_team_id
        FROM lpz_pending p
        JOIN team_games g ON g.game_id = p.game_id
        {where}
        ORDER BY g.game_date, g.game_id, p.player_id
        """,
        params,
    ).fetchall()


def _singles_for_games(conn: sqlite3.Connection, game_ids: List[int]) -> Dict[int, List[sqlite3.Row]]:
    if not game_ids:
        return {}
    placeholders = ",".join("?" for _ in game_ids)
    rows = conn.execute(
        f"""
        SELECT * FROM matches
        WHERE game_id IN ({placeholders}) AND match_type = 'singles' AND is_walkover = 0
        ORDER BY game_id, ordinal
        """,
        game_ids,
    ).fetchall()
    by_game: Dict[int, List[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_game[row["game_id"]].append(row)
    return by_game


def _player_official(conn: sqlite3.Connection, player_ids: set) -> Dict[int, Dict[str, Any]]:
    if not player_ids:
        return {}
    placeholders = ",".join("?" for _ in player_ids)
    rows = conn.execute(
        f"SELECT player_id, display_name, current_lpz FROM players WHERE player_id IN ({placeholders})",
        tuple(player_ids),
    ).fetchall()
    return {row["player_id"]: {"name": row["display_name"], "lpz": row["current_lpz"]} for row in rows}


def build_projections(conn: sqlite3.Connection, club_id: int, base: int = DEFAULT_BASE) -> List[Dict[str, Any]]:
    pending_rows = [
        row for row in _pending_rows(conn)
        if (conn.execute("SELECT club_id FROM players WHERE player_id = ?", (row["player_id"],)).fetchone() or {"club_id": None})["club_id"] == club_id
    ]
    if not pending_rows:
        return []

    pending_by_game: Dict[int, List[sqlite3.Row]] = defaultdict(list)
    for row in pending_rows:
        pending_by_game[row["game_id"]].append(row)
    games_order = sorted(pending_by_game, key=lambda gid: (pending_by_game[gid][0]["game_date"], gid))
    matches_by_game = _singles_for_games(conn, games_order)
    own_pending_ids = {row["player_id"] for row in pending_rows}

    all_match_player_ids = set(own_pending_ids)
    for matches in matches_by_game.values():
        for match in matches:
            if match["home_player1_id"]:
                all_match_player_ids.add(match["home_player1_id"])
            if match["away_player1_id"]:
                all_match_player_ids.add(match["away_player1_id"])
    official = _player_official(conn, all_match_player_ids)
    projected: Dict[int, Optional[int]] = {pid: info["lpz"] for pid, info in official.items()}

    game_deltas: Dict[Tuple[int, int], int] = defaultdict(int)
    game_after: Dict[Tuple[int, int], int] = {}
    game_start: Dict[Tuple[int, int], int] = {}
    game_positions: Dict[Tuple[int, int], Optional[str]] = {}
    game_encounters: Dict[Tuple[int, int], List[Dict[str, Any]]] = defaultdict(list)
    for game_id in games_order:
        start = dict(projected)
        deltas: Dict[int, int] = defaultdict(int)
        matches = matches_by_game.get(game_id, [])
        for match in matches:
            home_id, away_id = match["home_player1_id"], match["away_player1_id"]
            if home_id is None or away_id is None:
                continue
            if match["home_sets"] is None or match["away_sets"] is None:
                continue
            home_lpz = start.get(home_id)
            if home_lpz is None:
                home_lpz = match["home_lpz"]
            away_lpz = start.get(away_id)
            if away_lpz is None:
                away_lpz = match["away_lpz"]
            home_won = match["home_sets"] > match["away_sets"]
            home_position, away_position = match["home_code"], match["away_code"]
            if home_lpz is not None:
                game_positions[(game_id, home_id)] = home_position
                game_encounters[(game_id, home_id)].append({
                    "opponent_id": away_id,
                    "opponent_position": away_position,
                    "opponent_lpz": int(away_lpz) if away_lpz is not None else None,
                    "win": bool(home_won),
                })
            if away_lpz is not None:
                game_positions[(game_id, away_id)] = away_position
                game_encounters[(game_id, away_id)].append({
                    "opponent_id": home_id,
                    "opponent_position": home_position,
                    "opponent_lpz": int(home_lpz) if home_lpz is not None else None,
                    "win": not bool(home_won),
                })
            if home_lpz is None or away_lpz is None:
                continue
            deltas[home_id] += encounter_delta(home_lpz, away_lpz, home_won, base)
            deltas[away_id] += encounter_delta(away_lpz, home_lpz, not home_won, base)
        for pid, delta in deltas.items():
            base_lpz = start.get(pid)
            if base_lpz is not None:
                projected[pid] = base_lpz + delta
                game_deltas[(game_id, pid)] += delta
        for row in pending_by_game[game_id]:
            pid = row["player_id"]
            if start.get(pid) is not None:
                game_start[(game_id, pid)] = int(start[pid])
            if projected.get(pid) is not None:
                game_after[(game_id, pid)] = int(projected[pid])

    projections: Dict[int, Dict[str, Any]] = {}
    for row in pending_rows:
        pid = row["player_id"]
        info = official.get(pid) or {}
        official_lpz = info.get("lpz")
        final_lpz = projected.get(pid)
        if official_lpz is None or final_lpz is None:
            continue
        if pid not in projections:
            projections[pid] = {
                "player_id": pid,
                "position": None,
                "team_id": row["team_id"],
                "official_lpz": int(official_lpz),
                "projected_lpz": int(final_lpz),
                "delta": int(final_lpz) - int(official_lpz),
                "games": [],
            }
        if row["team_id"] == row["home_team_id"]:
            opponent_team_id = row["away_team_id"]
        elif row["team_id"] == row["away_team_id"]:
            opponent_team_id = row["home_team_id"]
        else:
            opponent_team_id = None
        projections[pid]["games"].append(
            {
                "game_id": row["game_id"],
                "date": row["game_date"],
                "league_name": row["league_name"],
                "round": row["round"],
                "opponent_team_id": opponent_team_id,
                "position": game_positions.get((row["game_id"], pid)),
                "delta": int(game_deltas.get((row["game_id"], pid), 0)),
                "starting_lpz": int(game_start.get((row["game_id"], pid), official_lpz)),
                "projected_lpz": int(game_after.get((row["game_id"], pid), final_lpz)),
                "encounters": game_encounters.get((row["game_id"], pid), []),
            }
        )
    result = [item for item in projections.values() if item["delta"] != 0]
    for item in result:
        item["games"].sort(key=lambda game: (game["date"], game["game_id"]))
        first_game = item["games"][0]
        item["position"] = first_game.get("position")
        item["calculator"] = {
            "starting_lpz": first_game["starting_lpz"],
            "encounters": [encounter for game in item["games"] for encounter in game["encounters"]],
        }
    result.sort(key=lambda item: (-abs(item["delta"]), item.get("position") or "", item["player_id"]))
    return result


def build_recent_players(
    conn: sqlite3.Connection,
    recent_rows: List[sqlite3.Row],
    own_team_ids: set,
    base: int = DEFAULT_BASE,
) -> List[Dict[str, Any]]:
    """Build calculator presets for own players who played singles in recent games."""
    if not recent_rows:
        return []
    info_cache: Dict[int, Optional[Dict[str, Any]]] = {}

    def player_info(player_id: Optional[int]) -> Optional[Dict[str, Any]]:
        if player_id is None:
            return None
        if player_id not in info_cache:
            row = conn.execute(
                "SELECT player_id, display_name, current_lpz FROM players WHERE player_id = ?",
                (player_id,),
            ).fetchone()
            info_cache[player_id] = (
                {"name": row["display_name"], "lpz": row["current_lpz"]} if row is not None else None
            )
        return info_cache[player_id]

    entries: Dict[int, Dict[str, Any]] = {}
    ordered_games = sorted(recent_rows, key=lambda row: (row["game_date"], row["game_id"]))
    for game in ordered_games:
        game_id = game["game_id"]
        home_id, away_id = int(game["home_team_id"]), int(game["away_team_id"])
        home_own, away_own = home_id in own_team_ids, away_id in own_team_ids
        if not (home_own or away_own):
            continue
        matches = conn.execute(
            """
            SELECT * FROM matches
            WHERE game_id = ? AND match_type = 'singles' AND is_walkover = 0
            ORDER BY ordinal
            """,
            (game_id,),
        ).fetchall()
        game_players: Dict[int, Dict[str, Any]] = {}
        for match in matches:
            sides = (
                ("home", "away", home_own, home_id, away_id),
                ("away", "home", away_own, away_id, home_id),
            )
            for side, other, is_own, team_id, opponent_team_id in sides:
                if not is_own:
                    continue
                player_id = match[f"{side}_player1_id"]
                opponent_id = match[f"{other}_player1_id"]
                if player_id is None:
                    continue
                info = player_info(player_id)
                if info is None:
                    continue
                own_sets, other_sets = match[f"{side}_sets"], match[f"{other}_sets"]
                if own_sets is None or other_sets is None:
                    continue
                starting_lpz = match[f"{side}_lpz"]
                if starting_lpz is None:
                    starting_lpz = info["lpz"]
                group = game_players.setdefault(
                    player_id,
                    {"starting_lpz": starting_lpz, "team_id": team_id, "position": match[f"{side}_code"], "encounters": []},
                )
                if group.get("position") is None:
                    group["position"] = match[f"{side}_code"]
                if group["starting_lpz"] is None:
                    group["starting_lpz"] = starting_lpz
                if starting_lpz is None:
                    continue
                opponent_lpz = match[f"{other}_lpz"]
                opponent_info = player_info(opponent_id)
                if opponent_lpz is None and opponent_info is not None:
                    opponent_lpz = opponent_info["lpz"]
                group["encounters"].append({
                    "opponent_id": opponent_id,
                    "opponent_position": match[f"{other}_code"],
                    "opponent_lpz": int(opponent_lpz) if opponent_lpz is not None else None,
                    "win": bool(own_sets > other_sets),
                })
        for player_id, group in game_players.items():
            info = player_info(player_id) or {}
            starting_lpz = group["starting_lpz"]
            if starting_lpz is None:
                continue
            encounters = group["encounters"]
            game_delta = sum(
                encounter_delta(starting_lpz, encounter["opponent_lpz"], encounter["win"], base)
                for encounter in encounters if encounter["opponent_lpz"] is not None
            )
            existing = entries.get(player_id)
            if existing is None:
                entries[player_id] = {
                    "player_id": player_id,
                    "position": group.get("position"),
                    "team_id": group["team_id"],
                    "official_lpz": info.get("lpz"),
                    "starting_lpz": int(starting_lpz),
                    "encounters": list(encounters),
                    "latest_game": {
                        "game_id": game_id,
                        "date": game["game_date"],
                        "league_name": game["league_name"],
                        "round": game["round"],
                        "opponent_team_id": away_id if group["team_id"] == home_id else home_id,
                        "starting_lpz": int(starting_lpz),
                        "delta": game_delta,
                        "projected_lpz": int(starting_lpz) + game_delta,
                        "encounters": list(encounters),
                    },
                }
            else:
                if existing.get("position") is None:
                    existing["position"] = group.get("position")
                existing["encounters"].extend(encounters)
                existing["latest_game"] = {
                    "game_id": game_id,
                    "date": game["game_date"],
                    "league_name": game["league_name"],
                    "round": game["round"],
                    "opponent_team_id": away_id if group["team_id"] == home_id else home_id,
                    "starting_lpz": int(existing["starting_lpz"]),
                    "encounters": list(existing["encounters"]),
                }
    result = []
    for item in entries.values():
        starting_lpz = int(item["starting_lpz"])
        encounters = item["encounters"]
        delta = sum(
            encounter_delta(starting_lpz, encounter["opponent_lpz"], encounter["win"], base)
            for encounter in encounters if encounter["opponent_lpz"] is not None
        )
        projected_lpz = starting_lpz + delta
        item["delta"] = delta
        item["projected_lpz"] = projected_lpz
        item["calculator"] = {"starting_lpz": starting_lpz, "encounters": encounters}
        item["latest_game"]["starting_lpz"] = starting_lpz
        item["latest_game"]["delta"] = delta
        item["latest_game"]["projected_lpz"] = projected_lpz
        item["latest_game"]["encounters"] = encounters
        result.append(item)
    result.sort(key=lambda item: (item["latest_game"]["date"], item["latest_game"]["game_id"]), reverse=True)
    return result


def compute_player_targets(
    conn: sqlite3.Connection,
    player_id: int,
    baseline_lpz: int,
    base: int = DEFAULT_BASE,
) -> List[int]:
    """Return the projected official LPZ after each pending game, in chronological order."""
    rows = _pending_rows(conn, player_id=player_id)
    if not rows:
        return []
    game_order: List[int] = []
    seen = set()
    for row in rows:
        if row["game_id"] not in seen:
            seen.add(row["game_id"])
            game_order.append(row["game_id"])
    matches_by_game = _singles_for_games(conn, game_order)
    current = int(baseline_lpz)
    targets: List[int] = []
    for game_id in game_order:
        delta = 0
        for match in matches_by_game.get(game_id, []):
            home_id, away_id = match["home_player1_id"], match["away_player1_id"]
            if match["home_sets"] is None or match["away_sets"] is None:
                continue
            if home_id == player_id and away_id is not None:
                opponent_lpz = match["away_lpz"]
                if opponent_lpz is None:
                    row = conn.execute("SELECT current_lpz FROM players WHERE player_id = ?", (away_id,)).fetchone()
                    opponent_lpz = row["current_lpz"] if row else None
                if opponent_lpz is not None:
                    delta += encounter_delta(current, opponent_lpz, match["home_sets"] > match["away_sets"], base)
            elif away_id == player_id and home_id is not None:
                opponent_lpz = match["home_lpz"]
                if opponent_lpz is None:
                    row = conn.execute("SELECT current_lpz FROM players WHERE player_id = ?", (home_id,)).fetchone()
                    opponent_lpz = row["current_lpz"] if row else None
                if opponent_lpz is not None:
                    delta += encounter_delta(current, opponent_lpz, match["away_sets"] > match["home_sets"], base)
        current += delta
        targets.append(current)
    return targets


def reconcile_player_pending(
    conn: sqlite3.Connection,
    player_id: int,
    old_lpz: Optional[int],
    fresh_lpz: Optional[int],
    base: int = DEFAULT_BASE,
) -> int:
    """Remove pending rows whose projected delta is now included in the official LPZ.

    Returns the number of pending game rows removed.
    """
    rows = _pending_rows(conn, player_id=player_id)
    if not rows or old_lpz is None or fresh_lpz is None:
        return 0
    targets = compute_player_targets(conn, player_id, int(old_lpz), base)
    matched = -1
    for index, target in enumerate(targets):
        if int(target) == int(fresh_lpz):
            matched = index
    if matched >= 0:
        # Also removes a leading zero-net prefix when the official value is still unchanged.
        delete_rows = rows[: matched + 1]
    elif int(fresh_lpz) == int(old_lpz):
        return 0
    else:
        # Official rating diverged (for example a different base): stop projecting this player.
        delete_rows = rows
    game_ids = [row["game_id"] for row in delete_rows]
    if not game_ids:
        return 0
    placeholders = ",".join("?" for _ in game_ids)
    conn.execute(
        f"DELETE FROM lpz_pending WHERE player_id = ? AND game_id IN ({placeholders})",
        [player_id] + game_ids,
    )
    return len(delete_rows)
