"""Incremental sync from TischtennisLive into SQLite."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode

from .client import BetTVClient
from .config import Config
from .db import record_lpz, utcnow
from .projections import reconcile_player_pending
from .parsers import (
    clean_space,
    clubs_match,
    is_cup_league_name,
    normalize_key,
    parse_club_schedule_plan,
    parse_club_teams,
    parse_league_lpz_html,
    parse_match_report,
    parse_player_name,
    parse_player_profile_lpz,
    parse_schedule_xml,
    parse_team_page,
    parse_xml_root,
    player_surname,
)

logger = logging.getLogger(__name__)


@dataclass
class ScrapeStats:
    teams: int = 0
    leagues: int = 0
    rosters: int = 0
    lpz_entries: int = 0
    games_seen: int = 0
    games_stored: int = 0
    reports_fetched: int = 0
    reports_failed: int = 0
    matches_stored: int = 0
    lpz_snapshots: int = 0
    detail_refreshes: int = 0
    leagues_unchanged: int = 0
    schedule_changes: int = 0
    xml_schedule_fetches: int = 0
    pending_refreshes: int = 0
    requests: int = 0

    def as_dict(self) -> Dict[str, int]:
        return dict(self.__dict__)


def _parse_iso_utc(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _recent_game_observed_at(game_date: Optional[str], now: str) -> Optional[str]:
    """Mark results observed close to their actual match date as 'new' for the 24h window.

    This prevents the first run / a migration from treating months-old historical results
    as newly completed games.
    """
    if not game_date:
        return None
    try:
        played = datetime.fromisoformat(game_date)
        observed = datetime.fromisoformat(now.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None
    age = observed - played
    if timedelta(hours=-24) <= age <= timedelta(hours=72):
        return now
    return None


def synthetic_player_id(key: str) -> int:
    digest = hashlib.sha1(key.encode("utf-8")).digest()
    number = int.from_bytes(digest[:8], "big") & ((1 << 62) - 1)
    return -(number + 1)


def _player_display(raw: str) -> str:
    return parse_player_name(raw)[1]


def _upsert_team(
    conn: sqlite3.Connection,
    team_id: int,
    name: Optional[str],
    schedule_name: Optional[str],
    league_id: Optional[int],
    league_name: Optional[str],
    season: Optional[str],
    is_own: bool,
    now: str,
) -> None:
    existing = conn.execute("SELECT * FROM teams WHERE team_id = ?", (team_id,)).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO teams (team_id, club_id, name, schedule_name, league_id, league_name, season,
                               is_own_club, withdrawn, last_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                team_id,
                None,
                name or schedule_name or f"Team {team_id}",
                schedule_name or name,
                league_id,
                league_name,
                season,
                1 if is_own else 0,
                now,
            ),
        )
        return

    own = bool(existing["is_own_club"]) or is_own
    if own:
        new_name = name or existing["name"]
        new_schedule_name = schedule_name or existing["schedule_name"] or new_name
    else:
        new_name = name or schedule_name or existing["name"]
        new_schedule_name = schedule_name or name or existing["schedule_name"]
    conn.execute(
        """
        UPDATE teams SET
            name = ?, schedule_name = ?,
            league_id = COALESCE(?, league_id),
            league_name = COALESCE(?, league_name),
            season = COALESCE(?, season),
            is_own_club = ?, last_seen_at = ?
        WHERE team_id = ?
        """,
        (new_name, new_schedule_name, league_id, league_name, season, 1 if own else 0, now, team_id),
    )


def _upsert_player(
    conn: sqlite3.Connection,
    player_id: int,
    display_name: str,
    team_id: Optional[int],
    club_id: Optional[int],
    lpz: Optional[int],
    is_synthetic: bool,
    source: str,
    now: str,
    stats: Optional[ScrapeStats] = None,
) -> None:
    display_name = clean_space(display_name)
    if not display_name:
        return
    existing = conn.execute("SELECT * FROM players WHERE player_id = ?", (player_id,)).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO players (player_id, name, display_name, team_id, club_id, current_lpz,
                                 last_updated, is_synthetic)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                player_id,
                display_name,
                display_name,
                team_id,
                club_id,
                lpz,
                now if lpz is not None else None,
                1 if is_synthetic else 0,
            ),
        )
    else:
        new_name = display_name or existing["name"]
        new_team = team_id if team_id is not None else existing["team_id"]
        new_club = club_id if club_id is not None else existing["club_id"]
        new_lpz = lpz if lpz is not None else existing["current_lpz"]
        new_updated = now if lpz is not None else existing["last_updated"]
        new_synthetic = 0 if (not is_synthetic or not existing["is_synthetic"]) else 1
        conn.execute(
            """
            UPDATE players SET name = ?, display_name = ?, team_id = ?, club_id = ?,
                               current_lpz = ?, last_updated = ?, is_synthetic = ?
            WHERE player_id = ?
            """,
            (new_name, new_name, new_team, new_club, new_lpz, new_updated, new_synthetic, player_id),
        )
    if lpz is not None and record_lpz(conn, player_id, lpz, source, now) and stats is not None:
        stats.lpz_snapshots += 1


def _upsert_game(
    conn: sqlite3.Connection,
    game: Dict[str, Any],
    league_id: int,
    league_name: Optional[str],
    season: Optional[str],
    now: str,
    round_no: Optional[int] = None,
) -> bool:
    existing = conn.execute(
        "SELECT game_id, home_score, away_score FROM team_games WHERE game_id = ?",
        (game["game_id"],),
    ).fetchone()
    if existing is None:
        completed = game["home_score"] is not None and game["away_score"] is not None
        completed_observed_at = _recent_game_observed_at(game["game_date"], now) if completed else None
        conn.execute(
            """
            INSERT INTO team_games (game_id, league_id, league_name, season, round, game_no, game_date,
                                    home_team_id, away_team_id, home_score, away_score, result_text,
                                    venue, source_url, matches_scraped, last_checked, last_seen_at,
                                    completed_observed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?)
            """,
            (
                game["game_id"], league_id, league_name, season, round_no, game["game_no"], game["game_date"],
                game["home_team_id"], game["away_team_id"], game["home_score"], game["away_score"],
                game["result_text"], game["venue"], game["source_url"], now, completed_observed_at,
            ),
        )
        return completed
    else:
        became_completed = (
            existing["home_score"] is None
            and existing["away_score"] is None
            and game["home_score"] is not None
            and game["away_score"] is not None
        )
        score_changed = (
            existing["home_score"] is not None
            and existing["away_score"] is not None
            and game["home_score"] is not None
            and game["away_score"] is not None
            and (int(existing["home_score"]), int(existing["away_score"]))
            != (int(game["home_score"]), int(game["away_score"]))
        )
        conn.execute(
            """
            UPDATE team_games SET
                league_id = ?, league_name = COALESCE(?, league_name), season = COALESCE(?, season),
                round = COALESCE(?, round),
                game_no = ?, game_date = ?, home_team_id = ?, away_team_id = ?,
                home_score = COALESCE(?, home_score), away_score = COALESCE(?, away_score),
                result_text = CASE
                    WHEN ? <> '' THEN ?
                    WHEN ? IS NULL AND ? IS NULL THEN ''
                    ELSE result_text
                END,
                venue = CASE WHEN ? <> '' THEN ? ELSE venue END,
                source_url = CASE WHEN ? <> '' THEN ? ELSE source_url END,
                matches_scraped = CASE WHEN ? THEN 0 ELSE matches_scraped END,
                last_checked = CASE WHEN ? THEN NULL ELSE last_checked END,
                completed_observed_at = CASE WHEN ? THEN ? ELSE completed_observed_at END,
                last_seen_at = ?
            WHERE game_id = ?
            """,
            (
                league_id, league_name, season, round_no, game["game_no"], game["game_date"],
                game["home_team_id"], game["away_team_id"], game["home_score"], game["away_score"],
                game["result_text"], game["result_text"],
                game["home_score"], game["away_score"],
                game["venue"], game["venue"],
                game["source_url"], game["source_url"],
                1 if score_changed else 0, 1 if score_changed else 0,
                1 if (became_completed or score_changed) else 0, now,
                now, game["game_id"],
            ),
        )
        return bool(score_changed or became_completed)


class Scraper:
    def __init__(
        self,
        config: Config,
        conn: sqlite3.Connection,
        client: Optional[BetTVClient] = None,
        only_league_ids: Optional[Iterable[int]] = None,
        max_reports: Optional[int] = None,
    ) -> None:
        self.config = config
        self.conn = conn
        self.client = client or BetTVClient(
            config.base_url,
            config.user_agent,
            timeout=config.http_timeout,
            retries=config.http_retries,
            delay=config.http_delay,
        )
        self._owns_client = client is None
        self.only_league_ids = set(only_league_ids) if only_league_ids else None
        self.max_reports = max_reports
        self.stats = ScrapeStats()
        self.errors: List[str] = []
        self.now = utcnow()
        self.own_teams: List[Dict[str, Any]] = []
        self.own_team_ids: set = set()
        self.league_lpz: Dict[int, List[Dict[str, Any]]] = {}
        self.league_meta: Dict[int, Dict[str, Any]] = {}
        self.season: Optional[str] = None
        self.newly_completed_games: Dict[int, set] = {}
        self.lpz_before_refresh: Dict[int, Dict[int, Optional[int]]] = {}
        self.club_page_url = (
            f"{config.base_url}/default.aspx?"
            + urlencode({
                "L1": "Public", "L2": "Verein", "L2P": config.club_id,
                "Page": "Spielbetrieb", "Sportart": config.sportart,
            })
        )

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _error(self, message: str) -> None:
        logger.error(message)
        self.errors.append(message)

    def _get(self, url: str):
        return self.client.get(url)

    def _team_page_url(self, team: Dict[str, Any]) -> str:
        return f"{self.config.base_url}/?" + urlencode({
            "L1": "Ergebnisse", "L2": "TTStaffeln", "L2P": team["league_id"],
            "L3": "Mannschaften", "L3P": team["team_id"], "Page": "Gesamt",
        })

    def _league_lpz_url(self, league_id: int, round_no: Optional[int] = None) -> str:
        params = {
            "L1": "Ergebnisse", "L2": "TTStaffeln", "L2P": league_id,
            "L3": "Rangliste", "L4": "LivePZ",
        }
        if round_no is not None:
            params["L4P"] = round_no
        return f"{self.config.base_url}/?" + urlencode(params)

    def _schedule_url(self, league_id: int, round_no: int) -> str:
        return f"{self.config.base_url}/Export/default.aspx?" + urlencode({
            "LigaID": league_id, "Format": "XML", "SportArt": self.config.sportart,
            "Area": "Spielplan", "Runde": round_no,
        })

    def _club_schedule_url(self, round_no: int, season: Optional[str]) -> str:
        params = {
            "L1": "Public", "L2": "Verein", "L2P": self.config.club_id,
            "Page": "Spielbetrieb", "Sportart": self.config.sportart,
            "Page2": "Spielplan", "HID": 0, "Runde": round_no,
        }
        if season:
            params["Saison"] = season.split("/")[0]
        return f"{self.config.base_url}/default.aspx?" + urlencode(params)

    def _lpz_xml_url(self, league_id: int, round_no: int) -> str:
        return f"{self.config.base_url}/Export/default.aspx?" + urlencode({
            "LigaID": league_id, "Format": "XML", "SportArt": self.config.sportart,
            "Area": "EinzelRangliste", "Typ": "LivePZ", "Runde": round_no,
        })

    def _report_url(self, game: sqlite3.Row) -> str:
        if game["source_url"]:
            return self.client.absolute(game["source_url"])
        return f"{self.config.base_url}/?" + urlencode({
            "L1": "Ergebnisse", "L2": "TTStaffeln", "L2P": game["league_id"],
            "L3": "Spielbericht", "L3P": game["game_id"],
        })

    # ---- discovery -----------------------------------------------------

    def discover_teams(self) -> None:
        response = self._get(self.club_page_url)
        teams, season = parse_club_teams(response.text)
        # Cup competitions are intentionally out of scope for now: league games only.
        teams = [team for team in teams if not is_cup_league_name(team.get("league_name"))]
        if not teams:
            raise RuntimeError("No league teams found on the club overview page")
        if self.only_league_ids is not None:
            teams = [team for team in teams if team["league_id"] in self.only_league_ids]
        self.own_teams = teams
        self.own_team_ids = {team["team_id"] for team in teams}
        self.season = season
        self.stats.teams = len(teams)
        with self.conn:
            # On a full run, teams that disappeared from the club overview (for example
            # after a season change) remain in the database as history but are no longer
            # treated as current BSV teams.
            if self.only_league_ids is None and self.own_team_ids:
                placeholders = ",".join("?" for _ in self.own_team_ids)
                self.conn.execute(
                    f"UPDATE teams SET is_own_club = 0 WHERE is_own_club = 1 AND team_id NOT IN ({placeholders})",
                    tuple(sorted(self.own_team_ids)),
                )
            for team in teams:
                _upsert_team(
                    self.conn,
                    team_id=team["team_id"],
                    name=team["name"],
                    schedule_name=None,
                    league_id=team["league_id"],
                    league_name=team["league_name"],
                    season=team.get("season") or season,
                    is_own=True,
                    now=self.now,
                )
        logger.info("Discovered %d own teams for season %s", len(teams), season)

    # ---- league schedules and LPZ -------------------------------------

    def _round_is_skipped(self, league_id: int, round_no: int) -> bool:
        row = self.conn.execute(
            "SELECT available, last_checked FROM league_rounds WHERE league_id = ? AND round = ?",
            (league_id, round_no),
        ).fetchone()
        if row is None or row["available"]:
            return False
        checked = _parse_iso_utc(row["last_checked"])
        cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, self.config.round_retry_days))
        return checked is not None and checked > cutoff

    def _record_round(self, league_id: int, round_no: int, available: bool) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO league_rounds (league_id, round, available, last_checked)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(league_id, round) DO UPDATE SET
                    available = excluded.available, last_checked = excluded.last_checked
                """,
                (league_id, round_no, 1 if available else 0, self.now),
            )

    @staticmethod
    def _club_league_signature(rows: List[Dict[str, Any]]) -> str:
        relevant = []
        for row in rows:
            relevant.append({
                "game_id": row["game_id"],
                "round": row.get("round"),
                "game_date": row["game_date"],
                "home_name": row["home_name"],
                "away_name": row["away_name"],
                "home_score": row["home_score"],
                "away_score": row["away_score"],
                "result_text": row["result_text"],
                "marker": row["marker"],
            })
        relevant.sort(key=lambda game: game["game_id"])
        digest = hashlib.sha256(
            json.dumps(relevant, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return "club:" + digest

    def _prepare_club_schedules(self, league_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """Fetch the club-wide Spielplan pages (one per round) and compare each league."""
        all_rows: List[Dict[str, Any]] = []
        club_ok = True
        for round_no in (1, 2):
            url = self._club_schedule_url(round_no, self.season)
            try:
                response = self._get(url)
                parsed_rows = parse_club_schedule_plan(response.text)
                for row in parsed_rows:
                    row["round"] = round_no
                all_rows.extend(parsed_rows)
            except Exception as exc:
                self._error(f"Club schedule round {round_no}: {exc}")
                club_ok = False
        if not club_ok:
            return {
                league_id: {"changed": True, "ok": False, "hash": None, "club_rows": []}
                for league_id in league_ids
            }

        league_set = set(league_ids)
        rows_by_league: Dict[int, Dict[int, Dict[str, Any]]] = {}
        for row in all_rows:
            if row["league_id"] in league_set:
                rows_by_league.setdefault(row["league_id"], {})[row["game_id"]] = row

        results: Dict[int, Dict[str, Any]] = {}
        for league_id in league_ids:
            club_rows = list(rows_by_league.get(league_id, {}).values())
            signature = self._club_league_signature(club_rows)
            state = self.conn.execute(
                "SELECT schedule_hash FROM league_sync_state WHERE league_id = ?", (league_id,)
            ).fetchone()
            changed = state is None or state["schedule_hash"] != signature
            results[league_id] = {
                "changed": changed, "ok": True, "hash": signature, "club_rows": club_rows,
            }
        return results

    def _sync_round_from_club_rows(self, club_rows: List[Dict[str, Any]]) -> None:
        """The club-wide page is authoritative for Vorrunde/Rückrunde labels.

        Cup XML ``Runde`` values are cup rounds, not season halves, so align the stored
        round with the club-wide Spielplan grouping after XML has been applied.
        """
        if not club_rows:
            return
        updated = 0
        with self.conn:
            for row in club_rows:
                cursor = self.conn.execute(
                    "UPDATE team_games SET round = ? WHERE game_id = ? AND (round IS NULL OR round <> ?)",
                    (row.get("round"), row["game_id"], row.get("round")),
                )
                updated += cursor.rowcount
        if updated:
            logger.info("Aligned %d fixture round labels with the club-wide Spielplan", updated)

    def _set_club_schedule_state(self, league_id: int, club_hash: Optional[str], applied: bool) -> None:
        with self.conn:
            if applied and club_hash is not None:
                self.conn.execute(
                    """
                    INSERT INTO league_sync_state
                        (league_id, schedule_hash, schedule_checked_at, schedule_changed_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(league_id) DO UPDATE SET
                        schedule_hash = excluded.schedule_hash,
                        schedule_checked_at = excluded.schedule_checked_at,
                        schedule_changed_at = CASE
                            WHEN league_sync_state.schedule_hash IS NULL
                              OR league_sync_state.schedule_hash <> excluded.schedule_hash
                            THEN excluded.schedule_checked_at
                            ELSE league_sync_state.schedule_changed_at
                        END
                    """,
                    (league_id, club_hash, self.now, self.now),
                )
            else:
                # The club-wide check ran, but its change was not (or not yet) applied.
                self.conn.execute(
                    """
                    INSERT INTO league_sync_state (league_id, schedule_checked_at)
                    VALUES (?, ?)
                    ON CONFLICT(league_id) DO UPDATE SET
                        schedule_checked_at = excluded.schedule_checked_at
                    """,
                    (league_id, self.now),
                )

    def _xml_matches_club_rows(self, league_id: int, club_rows: List[Dict[str, Any]]) -> bool:
        """Verify that the detailed league XML has caught up with the club-wide page."""
        for row in club_rows:
            stored = self.conn.execute(
                "SELECT game_date, home_score, away_score FROM team_games WHERE game_id = ?",
                (row["game_id"],),
            ).fetchone()
            if stored is None:
                return False
            if (stored["game_date"] or "")[:16] != row["game_date"][:16]:
                return False
            if row["home_score"] is None or row["away_score"] is None:
                if stored["home_score"] is not None or stored["away_score"] is not None:
                    return False
            elif (stored["home_score"], stored["away_score"]) != (row["home_score"], row["away_score"]):
                return False
        return True

    def sync_league_schedule_xml(self, league_id: int) -> bool:
        """Fetch and apply detailed per-league XML only after the club-wide page changed."""
        self.stats.xml_schedule_fetches += 1
        round_ok = True
        for round_no in (1, 2):
            if self._round_is_skipped(league_id, round_no):
                logger.info("League %s round %s still unpublished; skipping until retry window", league_id, round_no)
                continue
            url = self._schedule_url(league_id, round_no)
            try:
                response = self._get(url)
                parsed = parse_schedule_xml(response.content)
            except Exception as exc:
                self._error(f"Schedule league {league_id} round {round_no}: {exc}")
                round_ok = False
                continue
            if parsed is None:
                self._record_round(league_id, round_no, False)
                logger.info("League %s round %s is not published yet", league_id, round_no)
                continue
            self._record_round(league_id, round_no, True)
            league_name = parsed["league_name"]
            season = parsed["season"]
            self.league_meta[league_id] = {"league_name": league_name, "season": season}
            # Keep own team names from the club page, but enrich them with the official league title.
            with self.conn:
                for team in self.own_teams:
                    if team["league_id"] == league_id:
                        self.conn.execute(
                            "UPDATE teams SET league_name = COALESCE(?, league_name), season = COALESCE(?, season) WHERE team_id = ?",
                            (league_name, season, team["team_id"]),
                        )
                for game in parsed["games"]:
                    self.stats.games_seen += 1
                    home_id = game["home_team_id"]
                    away_id = game["away_team_id"]
                    home_own = home_id in self.own_team_ids
                    away_own = away_id in self.own_team_ids
                    _upsert_team(self.conn, home_id, None, game["home_team_name"], league_id, league_name, season, home_own, self.now)
                    _upsert_team(self.conn, away_id, None, game["away_team_name"], league_id, league_name, season, away_own, self.now)
                    if not (home_own or away_own):
                        continue
                    became_completed = _upsert_game(
                        self.conn, game, league_id, league_name, season, self.now, round_no=round_no
                    )
                    if became_completed:
                        self.newly_completed_games.setdefault(league_id, set()).add(game["game_id"])
                    self.stats.games_stored += 1
            logger.info("League %s %s round %s: %d games", league_id, league_name, round_no, len(parsed["games"]))
        return round_ok

    def _fetch_league_lpz(self, league_id: int) -> List[Dict[str, Any]]:
        entries: Optional[List[Dict[str, Any]]] = None
        # Prefer the current Rückrunde ranking; before it starts, the server returns no table
        # and we fall back to Vorrunde and finally to the round-less default view.
        for round_no in (2, 1, None):
            try:
                response = self._get(self._league_lpz_url(league_id, round_no))
                parsed_entries = parse_league_lpz_html(response.text)
                if parsed_entries:
                    entries = parsed_entries
                    break
            except Exception as exc:
                logger.debug("League %s LivePZ HTML round %s failed: %s", league_id, round_no, exc)
        if not entries:
            logger.warning("League %s LivePZ HTML failed; trying XML export", league_id)
        if not entries:
            for round_no in (2, 1):
                try:
                    response = self._get(self._lpz_xml_url(league_id, round_no))
                    root = parse_xml_root(response.content, "Einzelrangliste")
                    if root is None:
                        continue
                    xml_entries = []
                    for node in root.findall(".//Eintrag"):
                        player_name = clean_space(node.findtext("Spieler"))
                        lpz_value = clean_space(node.findtext("Wert"))
                        if not player_name or not lpz_value:
                            continue
                        try:
                            lpz_int = int(lpz_value)
                        except ValueError:
                            continue
                        xml_entries.append({
                            "player_name": player_name,
                            "verein": clean_space(node.findtext("Verein")),
                            "team": clean_space(node.findtext("Team")),
                            "lpz": lpz_int,
                        })
                    if xml_entries:
                        entries = xml_entries
                        break
                except Exception as exc:
                    logger.debug("League %s LivePZ XML round %s failed: %s", league_id, round_no, exc)
        entries = entries or []
        self.league_lpz[league_id] = entries
        self.stats.lpz_entries += len(entries)
        with self.conn:
            self.conn.execute("DELETE FROM league_lpz WHERE league_id = ?", (league_id,))
            for entry in entries:
                key = normalize_key(entry.get("verein", "")) + "|" + normalize_key(entry["player_name"])
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO league_lpz
                        (league_id, player_key, player_name, verein, team, lpz, observed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (league_id, key, entry["player_name"], entry.get("verein"), entry.get("team"), entry["lpz"], self.now),
                )
        self._refresh_existing_players_from_lpz(league_id, entries)
        return entries

    def _refresh_existing_players_from_lpz(self, league_id: int, entries: List[Dict[str, Any]]) -> None:
        teams = self.conn.execute("SELECT * FROM teams WHERE league_id = ?", (league_id,)).fetchall()
        if not teams or not entries:
            return
        with self.conn:
            for entry in entries:
                entry_key = normalize_key(entry["player_name"])
                for team in teams:
                    team_name = team["schedule_name"] or team["name"]
                    if not clubs_match(team_name, entry.get("verein", "")):
                        continue
                    players = self.conn.execute("SELECT * FROM players WHERE team_id = ?", (team["team_id"],)).fetchall()
                    for player in players:
                        if player["club_id"] == self.config.club_id:
                            continue
                        if normalize_key(player["display_name"]) != entry_key:
                            continue
                        changed = record_lpz(self.conn, player["player_id"], entry["lpz"], "league_lpz", self.now)
                        if changed:
                            self.stats.lpz_snapshots += 1
                        self.conn.execute(
                            "UPDATE players SET current_lpz = ?, last_updated = ? WHERE player_id = ?",
                            (entry["lpz"], self.now, player["player_id"]),
                        )

    # ---- own team rosters ---------------------------------------------

    def sync_team_rosters(self, league_id: Optional[int] = None) -> None:
        teams = [team for team in self.own_teams if league_id is None or team["league_id"] == league_id]
        for team in teams:
            try:
                response = self._get(self._team_page_url(team))
                parsed = parse_team_page(response.text)
            except Exception as exc:
                self._error(f"Team page {team['team_id']}: {exc}")
                continue
            roster = parsed["roster"]
            entries = self.league_lpz.get(team["league_id"], [])
            with self.conn:
                self.conn.execute(
                    "UPDATE teams SET withdrawn = ? WHERE team_id = ?",
                    (1 if parsed["withdrawn"] else 0, team["team_id"]),
                )
                if roster:
                    self.conn.execute("DELETE FROM team_roster WHERE team_id = ?", (team["team_id"],))
                for player in roster:
                    lpz = player.get("lpz")
                    if lpz is None:
                        entry = self._find_lpz_entry(entries, player["display_name"], team["name"], singles=True)
                        if entry is not None:
                            lpz = entry["lpz"]
                    _upsert_player(
                        self.conn, player["player_id"], player["display_name"], team["team_id"],
                        self.config.club_id, lpz, False, "team_roster", self.now, self.stats,
                    )
                    self.conn.execute(
                        """
                        INSERT OR REPLACE INTO team_roster (team_id, player_id, position, lpz, observed_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (team["team_id"], player["player_id"], player.get("position"), lpz, self.now),
                    )
            self.stats.rosters += len(roster)
            logger.info("Team %s (%s): %d roster players%s", team["team_id"], team["name"], len(roster), " (withdrawn)" if parsed["withdrawn"] else "")

    # ---- LPZ lookup helpers -------------------------------------------

    @staticmethod
    def _find_lpz_entry(
        entries: List[Dict[str, Any]], raw_name: str, team_name: str, singles: bool
    ) -> Optional[Dict[str, Any]]:
        if not entries or not raw_name:
            return None
        display = _player_display(raw_name)
        wanted = normalize_key(display)
        if not wanted:
            return None
        if singles:
            candidates = [e for e in entries if normalize_key(e["player_name"]) == wanted]
        else:
            candidates = []
            for candidate in entries:
                parts = clean_space(candidate["player_name"]).split()
                last_token = normalize_key(parts[-1]) if parts else ""
                if last_token == wanted or (
                    clubs_match(team_name, candidate.get("verein", ""))
                    and normalize_key(candidate["player_name"]).endswith(wanted)
                ):
                    candidates.append(candidate)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        club_candidates = [e for e in candidates if clubs_match(team_name, e.get("verein", ""))]
        if len(club_candidates) == 1:
            return club_candidates[0]
        return None

    @staticmethod
    def _roster_indices(roster: List[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
        by_display: Dict[str, Dict[str, Any]] = {}
        by_surname: Dict[str, List[Dict[str, Any]]] = {}
        for slot in roster:
            by_display[normalize_key(slot.get("display_name") or slot.get("name") or "")] = slot
            surname_key = normalize_key(player_surname(slot.get("raw_name") or slot.get("name") or ""))
            if surname_key:
                by_surname.setdefault(surname_key, []).append(slot)
        return by_display, by_surname

    def _resolve_player(
        self,
        raw_name: str,
        team_id: int,
        team_name: str,
        is_own: bool,
        is_doubles: bool,
        roster_by_display: Dict[str, Dict[str, Any]],
        roster_by_surname: Dict[str, List[Dict[str, Any]]],
        league_entries: List[Dict[str, Any]],
    ) -> Optional[int]:
        raw_name = clean_space(raw_name)
        if not raw_name or raw_name.lower().startswith("kampflos"):
            return None
        display = _player_display(raw_name)
        norm = normalize_key(display)
        slot: Optional[Dict[str, Any]] = None
        if not is_doubles:
            slot = roster_by_display.get(norm)
            if slot is None:
                surname_matches = roster_by_surname.get(normalize_key(player_surname(raw_name)), [])
                if len(surname_matches) == 1:
                    slot = surname_matches[0]
        else:
            surname_matches = roster_by_surname.get(norm, [])
            if len(surname_matches) == 1:
                slot = surname_matches[0]

        lpz_entry = self._find_lpz_entry(league_entries, raw_name, team_name, singles=not is_doubles)
        lpz = lpz_entry["lpz"] if lpz_entry else None

        if slot is not None:
            display = slot.get("display_name") or display
            native_id = slot.get("player_id")
            if native_id:
                _upsert_player(
                    self.conn, int(native_id), display, team_id,
                    self.config.club_id if is_own else None, lpz, False, "match_report", self.now, self.stats,
                )
                return int(native_id)
            # A named substitute without a native PlayerID gets a stable synthetic ID.
            player_id = synthetic_player_id(f"{team_id}:{normalize_key(display)}")
            _upsert_player(
                self.conn, player_id, display, team_id,
                self.config.club_id if is_own else None, lpz, True, "match_report", self.now, self.stats,
            )
            return player_id

        # Look for an already known player on this team, including doubles-only synthetic entries.
        known = self.conn.execute("SELECT * FROM players WHERE team_id = ?", (team_id,)).fetchall()
        exact = [p for p in known if normalize_key(p["display_name"]) == norm]
        if exact:
            player = exact[0]
            _upsert_player(
                self.conn, player["player_id"], player["display_name"], team_id,
                self.config.club_id if is_own else None, lpz, bool(player["is_synthetic"]),
                "match_report", self.now, self.stats,
            )
            return int(player["player_id"])
        surname_key = normalize_key(player_surname(raw_name) if not is_doubles else raw_name)
        surname_known = [
            p for p in known
            if normalize_key(p["display_name"]).endswith(surname_key)
        ]
        if len(surname_known) == 1:
            player = surname_known[0]
            merged_display = display if not is_doubles else player["display_name"]
            _upsert_player(
                self.conn, player["player_id"], merged_display, team_id,
                self.config.club_id if is_own else None, lpz, bool(player["is_synthetic"]),
                "match_report", self.now, self.stats,
            )
            return int(player["player_id"])

        player_id = synthetic_player_id(f"{team_id}:{normalize_key(display)}")
        _upsert_player(
            self.conn, player_id, display, team_id,
            self.config.club_id if is_own else None, lpz, True, "match_report", self.now, self.stats,
        )
        return player_id

    # ---- match reports -------------------------------------------------

    def _pending_games(self, league_id: Optional[int] = None) -> List[sqlite3.Row]:
        cutoff = None
        if self.config.recheck_days > 0:
            cutoff = (
                datetime.now(timezone.utc) - timedelta(days=self.config.recheck_days)
            ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        own_teams = "SELECT team_id FROM teams WHERE is_own_club = 1"
        params: List[Any] = [cutoff, cutoff]
        league_filter = ""
        if league_id is not None:
            league_filter = "AND league_id = ?"
            params.append(league_id)
        elif self.only_league_ids:
            placeholders = ",".join("?" for _ in self.only_league_ids)
            league_filter = f"AND league_id IN ({placeholders})"
            params.extend(sorted(self.only_league_ids))
        sql = f"""
            SELECT * FROM team_games
            WHERE (home_team_id IN ({own_teams}) OR away_team_id IN ({own_teams}))
              AND home_score IS NOT NULL AND away_score IS NOT NULL
              AND (matches_scraped = 0 OR (? IS NOT NULL AND (last_checked IS NULL OR last_checked < ?)))
              {league_filter}
            ORDER BY game_date, game_id
        """
        return self.conn.execute(sql, params).fetchall()

    def sync_match_reports(self, league_id: Optional[int] = None) -> None:
        games = self._pending_games(league_id)
        logger.info("%d match reports pending", len(games))
        teams = {row["team_id"]: row for row in self.conn.execute("SELECT * FROM teams").fetchall()}
        for game in games:
            if self.max_reports is not None and self.stats.reports_fetched >= self.max_reports:
                break
            try:
                response = self._get(self._report_url(game))
                parsed = parse_match_report(response.text)
            except Exception as exc:
                self.stats.reports_failed += 1
                self._error(f"Match report {game['game_id']}: {exc}")
                continue
            self.stats.reports_fetched += 1
            try:
                with self.conn:
                    self._store_report(game, parsed, teams)
            except Exception as exc:
                self.stats.reports_failed += 1
                self._error(f"Store match report {game['game_id']}: {exc}")
                logger.exception("Could not store match report %s", game["game_id"])

    # ---- LPZ projections ----------------------------------------------

    def _capture_own_lpz(self, league_id: int) -> Dict[int, Optional[int]]:
        rows = self.conn.execute(
            """
            SELECT DISTINCT p.player_id, p.current_lpz
            FROM players p
            JOIN team_roster tr ON tr.player_id = p.player_id
            JOIN teams t ON t.team_id = tr.team_id
            WHERE p.club_id = ? AND t.is_own_club = 1 AND t.league_id = ?
            UNION
            SELECT p.player_id, p.current_lpz
            FROM players p
            JOIN teams t ON t.team_id = p.team_id
            WHERE p.club_id = ? AND t.is_own_club = 1 AND t.league_id = ?
            """,
            (self.config.club_id, league_id, self.config.club_id, league_id),
        ).fetchall()
        return {row["player_id"]: row["current_lpz"] for row in rows}

    def _league_has_pending_projections(self, league_id: int) -> bool:
        row = self.conn.execute(
            """
            SELECT 1 FROM lpz_pending p
            JOIN team_games g ON g.game_id = p.game_id
            WHERE g.league_id = ? LIMIT 1
            """,
            (league_id,),
        ).fetchone()
        return row is not None

    def _league_pending_player_ids(self, league_id: int) -> List[int]:
        rows = self.conn.execute(
            """
            SELECT DISTINCT p.player_id
            FROM lpz_pending p
            JOIN team_games g ON g.game_id = p.game_id
            WHERE g.league_id = ?
            """,
            (league_id,),
        ).fetchall()
        return [int(row["player_id"]) for row in rows]

    def _create_pending_projections(self, game: sqlite3.Row) -> int:
        league_id = int(game["league_id"])
        if int(game["game_id"]) not in self.newly_completed_games.get(league_id, set()):
            return 0
        old_lpz = self.lpz_before_refresh.get(league_id, {})
        if not old_lpz:
            return 0
        singles = self.conn.execute(
            """
            SELECT home_player1_id, away_player1_id
            FROM matches
            WHERE game_id = ? AND match_type = 'singles' AND is_walkover = 0
            """,
            (game["game_id"],),
        ).fetchall()
        created = 0
        for match in singles:
            for pid, team_id in (
                (match["home_player1_id"], int(game["home_team_id"])),
                (match["away_player1_id"], int(game["away_team_id"])),
            ):
                if pid is None or old_lpz.get(pid) is None:
                    continue
                player = self.conn.execute(
                    "SELECT club_id, current_lpz FROM players WHERE player_id = ?", (pid,)
                ).fetchone()
                if player is None or player["club_id"] != self.config.club_id or player["current_lpz"] is None:
                    continue
                cursor = self.conn.execute(
                    """
                    INSERT OR IGNORE INTO lpz_pending (game_id, player_id, team_id, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (game["game_id"], pid, team_id, self.now),
                )
                created += cursor.rowcount
        return created

    def _reconcile_pending_projections(self, league_id: int, old_lpz: Dict[int, Optional[int]]) -> int:
        removed_total = 0
        with self.conn:
            for player_id in self._league_pending_player_ids(league_id):
                if player_id not in old_lpz:
                    continue
                row = self.conn.execute(
                    "SELECT current_lpz FROM players WHERE player_id = ?", (player_id,)
                ).fetchone()
                if row is None or row["current_lpz"] is None:
                    continue
                removed = reconcile_player_pending(
                    self.conn, player_id, old_lpz[player_id], row["current_lpz"], self.config.lpz_base
                )
                if removed:
                    removed_total += removed
                    logger.info("Player %s: %d pending LPZ projection(s) now included officially", player_id, removed)
        return removed_total

    def _store_report(self, game: sqlite3.Row, parsed: Dict[str, Any], teams: Dict[int, sqlite3.Row]) -> None:
        home_id = int(game["home_team_id"])
        away_id = int(game["away_team_id"])
        home_team = teams[home_id]
        away_team = teams[away_id]
        home_own = bool(home_team["is_own_club"])
        away_own = bool(away_team["is_own_club"])
        league_entries = self.league_lpz.get(game["league_id"], [])
        if not league_entries:
            # The league may not have been visited in a --league debug run; read the cached table.
            rows = self.conn.execute(
                "SELECT player_name, verein, team, lpz FROM league_lpz WHERE league_id = ?",
                (game["league_id"],),
            ).fetchall()
            league_entries = [dict(row) for row in rows]
        home_display, home_surname = self._roster_indices(parsed["roster"]["home"])
        away_display, away_surname = self._roster_indices(parsed["roster"]["away"])

        previous_snapshots = {
            row["ordinal"]: (row["home_lpz"], row["away_lpz"])
            for row in self.conn.execute(
                "SELECT ordinal, home_lpz, away_lpz FROM matches WHERE game_id = ?",
                (game["game_id"],),
            ).fetchall()
        }
        self.conn.execute("DELETE FROM matches WHERE game_id = ?", (game["game_id"],))
        for match in parsed["matches"]:
            is_doubles = match["match_type"] == "doubles"
            home_ids: List[Optional[int]] = []
            away_ids: List[Optional[int]] = []
            for raw in match["home_names"][:2]:
                home_ids.append(self._resolve_player(
                    raw, home_id, home_team["schedule_name"] or home_team["name"], home_own,
                    is_doubles, home_display, home_surname, league_entries,
                ))
            for raw in match["away_names"][:2]:
                away_ids.append(self._resolve_player(
                    raw, away_id, away_team["schedule_name"] or away_team["name"], away_own,
                    is_doubles, away_display, away_surname, league_entries,
                ))
            while len(home_ids) < 2:
                home_ids.append(None)
            while len(away_ids) < 2:
                away_ids.append(None)

            def side_lpz(player_ids: List[Optional[int]]) -> Optional[int]:
                values = []
                for pid in player_ids:
                    if pid is None:
                        continue
                    row = self.conn.execute("SELECT current_lpz FROM players WHERE player_id = ?", (pid,)).fetchone()
                    if row is not None and row["current_lpz"] is not None:
                        values.append(int(row["current_lpz"]))
                return sum(values) if values else None

            home_lpz = side_lpz(home_ids)
            away_lpz = side_lpz(away_ids)
            # Keep the LPZ snapshot captured when this report was first parsed. A later
            # correction/recheck may change names or scores, not historical ratings.
            previous = previous_snapshots.get(match["ordinal"])
            if previous is not None:
                if previous[0] is not None:
                    home_lpz = previous[0]
                if previous[1] is not None:
                    away_lpz = previous[1]
            self.conn.execute(
                """
                INSERT INTO matches (game_id, ordinal, match_type, home_code, away_code,
                                     home_player1_id, home_player2_id, away_player1_id, away_player2_id,
                                     home_lpz, away_lpz, home_sets, away_sets, home_points, away_points,
                                     set_scores, is_walkover)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    game["game_id"], match["ordinal"], match["match_type"], match["home_code"], match["away_code"],
                    home_ids[0], home_ids[1] if is_doubles else None,
                    away_ids[0], away_ids[1] if is_doubles else None,
                    home_lpz, away_lpz, match["home_sets"], match["away_sets"],
                    match["home_points"], match["away_points"], match["set_scores"],
                    1 if match["is_walkover"] else 0,
                ),
            )
            self.stats.matches_stored += 1
        self.conn.execute(
            "UPDATE team_games SET matches_scraped = 1, last_checked = ? WHERE game_id = ?",
            (self.now, game["game_id"]),
        )
        created = self._create_pending_projections(game)
        if created:
            logger.info("Report %s: tracking %d provisional LPZ value(s)", game["game_id"], created)
        logger.info(
            "Report %s: %d matches stored (%s %s:%s %s)",
            game["game_id"], len(parsed["matches"]), home_team["name"],
            game["home_score"], game["away_score"], away_team["name"],
        )

    # ---- detail-refresh gating ----------------------------------------

    def _needs_detail_refresh(self, league_id: int, schedule_result: Dict[str, Any]) -> Tuple[bool, str]:
        if not schedule_result.get("ok", True):
            return True, "schedule fetch had errors"
        if schedule_result.get("changed"):
            return True, "schedule changed"
        state = self.conn.execute(
            "SELECT detail_refreshed_at FROM league_sync_state WHERE league_id = ?", (league_id,)
        ).fetchone()
        if state is None or not state["detail_refreshed_at"]:
            return True, "no previous detail refresh"
        if self._pending_games(league_id):
            return True, "unfinished match reports"
        if self.config.idle_refresh_days > 0:
            refreshed = _parse_iso_utc(state["detail_refreshed_at"])
            if refreshed is not None and datetime.now(timezone.utc) - refreshed >= timedelta(days=self.config.idle_refresh_days):
                return True, "idle refresh interval elapsed"
        return False, "unchanged"

    def _mark_detail_refreshed(self, league_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE league_sync_state SET detail_refreshed_at = ? WHERE league_id = ?",
                (self.now, league_id),
            )

    # ---- recent-game opponent LPZ enrichment --------------------------

    def _enrich_recent_game_opponents(self) -> None:
        """Fill missing opponent LPZ snapshots for games inside the 48-hour window.

        League opponents normally have a rating from league ranking. Cross-league cup
        opponents often do not, so read their current LPZ from their BETTV profile.
        """
        now_utc = datetime.fromisoformat(self.now.replace("Z", "+00:00")).astimezone(timezone.utc)
        cutoff_dt = (now_utc - timedelta(hours=48)).replace(microsecond=0)
        cutoff_utc = cutoff_dt.isoformat().replace("+00:00", "Z")
        cutoff_local = cutoff_dt.replace(tzinfo=None).isoformat()
        rows = self.conn.execute(
            """
            SELECT m.game_id, m.ordinal, m.home_player1_id, m.away_player1_id,
                   m.home_lpz, m.away_lpz, g.league_id,
                   p1.current_lpz AS home_current, p2.current_lpz AS away_current
            FROM matches m
            JOIN team_games g ON g.game_id = m.game_id
            LEFT JOIN players p1 ON p1.player_id = m.home_player1_id
            LEFT JOIN players p2 ON p2.player_id = m.away_player1_id
            WHERE g.home_score IS NOT NULL AND g.away_score IS NOT NULL
              AND (
                    (g.completed_observed_at IS NOT NULL AND g.completed_observed_at >= ?)
                 OR (g.completed_observed_at IS NULL AND g.game_date >= ?)
                  )
              AND (g.home_team_id IN (SELECT team_id FROM teams WHERE is_own_club = 1)
                   OR g.away_team_id IN (SELECT team_id FROM teams WHERE is_own_club = 1))
              AND m.match_type = 'singles' AND m.is_walkover = 0
            """,
            (cutoff_utc, cutoff_local),
        ).fetchall()
        if not rows:
            return
        missing = {}
        for row in rows:
            for pid, current in ((row["home_player1_id"], row["home_current"]), (row["away_player1_id"], row["away_current"])):
                if pid is not None and pid > 0 and current is None:
                    missing[pid] = int(row["league_id"])
        fetched = 0
        for pid, league_id in missing.items():
            lpz = None
            for page in ("Vorrunde", "Rueckrunde"):
                url = f"{self.config.base_url}/?" + urlencode({
                    "L1": "Ergebnisse", "L2": "TTStaffeln", "L2P": league_id,
                    "L3": "Spieler", "L3P": pid, "Page": page,
                })
                try:
                    response = self._get(url)
                    lpz = parse_player_profile_lpz(response.text)
                    break
                except Exception as exc:
                    logger.debug("Profile LPZ lookup for %s failed on %s: %s", pid, page, exc)
            if lpz is None:
                logger.warning("Could not read LivePZ from BETTV profile for player %s", pid)
                continue
            player = self.conn.execute("SELECT display_name FROM players WHERE player_id = ?", (pid,)).fetchone()
            if player is None:
                continue
            with self.conn:
                _upsert_player(
                    self.conn, pid, player["display_name"], None, None, lpz, False,
                    "opponent_profile", self.now, self.stats,
                )
            fetched += 1
        if fetched:
            logger.info("Read LivePZ from %d opponent profile(s) for recent games", fetched)
        with self.conn:
            current = {
                row["player_id"]: row["current_lpz"]
                for row in self.conn.execute(
                    "SELECT player_id, current_lpz FROM players WHERE current_lpz IS NOT NULL"
                ).fetchall()
            }
            for row in rows:
                for side, pid, snapshot in (
                    ("home", row["home_player1_id"], row["home_lpz"]),
                    ("away", row["away_player1_id"], row["away_lpz"]),
                ):
                    if snapshot is None and pid in current:
                        self.conn.execute(
                            f"UPDATE matches SET {side}_lpz = ? WHERE game_id = ? AND ordinal = ?",
                            (current[pid], row["game_id"], row["ordinal"]),
                        )

    # ---- orchestration -------------------------------------------------

    def run(self) -> Tuple[ScrapeStats, List[str]]:
        started = time.monotonic()
        try:
            self.discover_teams()
            league_ids = sorted({team["league_id"] for team in self.own_teams})
            schedule_results = self._prepare_club_schedules(league_ids)
            for league_id in league_ids:
                self.stats.leagues += 1
                schedule_result = schedule_results[league_id]
                if schedule_result["changed"] or not schedule_result["ok"]:
                    if schedule_result["ok"]:
                        self.stats.schedule_changes += 1
                    xml_ok = self.sync_league_schedule_xml(league_id)
                    if not xml_ok:
                        schedule_result["ok"] = False
                    if schedule_result["ok"] and schedule_result.get("hash"):
                        if self._xml_matches_club_rows(league_id, schedule_result.get("club_rows", [])):
                            self._set_club_schedule_state(league_id, schedule_result["hash"], applied=True)
                            logger.info("League %s schedule change applied via XML", league_id)
                        else:
                            # Keep the old hash so the next run sees the change again and retries.
                            self._set_club_schedule_state(league_id, None, applied=False)
                            schedule_result["ok"] = False
                            logger.warning(
                                "League %s: detailed XML has not caught up with the club-wide schedule; will retry",
                                league_id,
                            )
                else:
                    self._set_club_schedule_state(league_id, None, applied=False)
                    logger.info("League %s schedule unchanged on club-wide Spielplan", league_id)
                self._sync_round_from_club_rows(schedule_result.get("club_rows", []))
                needs_refresh, reason = self._needs_detail_refresh(league_id, schedule_result)
                if not needs_refresh:
                    if self._league_has_pending_projections(league_id):
                        self.stats.pending_refreshes += 1
                        old_lpz = self._capture_own_lpz(league_id)
                        logger.info("League %s: checking official LPZ for pending projections", league_id)
                        self.sync_team_rosters(league_id)
                        self._reconcile_pending_projections(league_id, old_lpz)
                    else:
                        self.stats.leagues_unchanged += 1
                        logger.info("League %s unchanged; skipping LivePZ, rosters and reports", league_id)
                    continue
                self.stats.detail_refreshes += 1
                errors_before = len(self.errors)
                old_lpz = self._capture_own_lpz(league_id)
                self.lpz_before_refresh[league_id] = old_lpz
                logger.info("League %s: refreshing LivePZ, rosters and reports (%s)", league_id, reason)
                try:
                    self._fetch_league_lpz(league_id)
                except Exception as exc:
                    self._error(f"League {league_id} LivePZ: {exc}")
                self.sync_team_rosters(league_id)
                self.sync_match_reports(league_id)
                self._reconcile_pending_projections(league_id, old_lpz)
                if len(self.errors) == errors_before:
                    self._mark_detail_refreshed(league_id)
                else:
                    logger.warning("League %s had errors; details will be retried on the next run", league_id)
            self._enrich_recent_game_opponents()
        finally:
            self.stats.requests = self.client.request_count
            self.close()
        logger.info(
            "Scrape finished in %.1fs: %s",
            time.monotonic() - started,
            json.dumps(self.stats.as_dict(), sort_keys=True),
        )
        return self.stats, self.errors
