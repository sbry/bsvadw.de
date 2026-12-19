import tempfile
import unittest
from pathlib import Path

from bettv.db import connect, init_db
from bettv.projections import (
    build_projections,
    build_recent_players,
    compute_player_targets,
    encounter_delta,
    encounter_probability,
    reconcile_player_pending,
)


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(Path(self.tmp.name) / "test.sqlite3")
        init_db(self.conn)
        with self.conn:
            for team_id, name in ((1, "BSV 1"), (2, "Opponent A"), (3, "Opponent B")):
                self.conn.execute(
                    "INSERT INTO teams (team_id, name, schedule_name, league_id, league_name, season, is_own_club, last_seen_at) "
                    "VALUES (?, ?, ?, 21917, 'Testliga', '2026/27', ?, '2026-12-19T00:00:00Z')",
                    (team_id, name, name, 1 if team_id == 1 else 0),
                )
            for player_id, name, club_id, team_id in (
                (10, "Alice Own", 1198, 1),
                (20, "Bob Opponent", None, 2),
                (30, "Cara Opponent", None, 3),
            ):
                self.conn.execute(
                    "INSERT INTO players (player_id, name, display_name, team_id, club_id, current_lpz, last_updated, is_synthetic) "
                    "VALUES (?, ?, ?, ?, ?, 1600, '2026-12-19T00:00:00Z', 0)",
                    (player_id, name, name, team_id, club_id),
                )
            for game_id, date, away in (
                (100, "2026-12-20T19:00:00", 2),
                (101, "2026-12-21T19:00:00", 3),
            ):
                self.conn.execute(
                    "INSERT INTO team_games (game_id, league_id, league_name, season, round, game_no, game_date, "
                    "home_team_id, away_team_id, home_score, away_score, result_text, matches_scraped, last_checked, last_seen_at) "
                    "VALUES (?, 21917, 'Testliga', '2026/27', 1, ?, ?, 1, ?, 6, 3, '6 : 3', 1, '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')",
                    (game_id, game_id, date, away),
                )
                self.conn.execute(
                    "INSERT INTO matches (game_id, ordinal, match_type, home_code, away_code, home_player1_id, away_player1_id, "
                    "home_lpz, away_lpz, home_sets, away_sets, home_points, away_points, set_scores, is_walkover) "
                    "VALUES (?, 1, 'singles', 'E1', ?, 10, ?, 1600, 1600, 3, 1, 1, 0, '11:5, 11:5, 9:11, 11:5', 0)",
                    (game_id, "E2" if game_id == 101 else "E1", 20 if game_id == 100 else 30),
                )
                self.conn.execute(
                    "INSERT INTO lpz_pending (game_id, player_id, team_id, created_at) VALUES (?, 10, 1, '2026-12-20T00:00:00Z')",
                    (game_id,),
                )

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_formula_matches_lpz_calculator(self):
        self.assertAlmostEqual(encounter_probability(1600, 1600), 0.5)
        self.assertEqual(encounter_delta(1600, 1600, True, 16), 8)
        self.assertEqual(encounter_delta(1600, 1600, False, 16), -8)
        # JavaScript Math.round rounds .5 toward +infinity.
        self.assertEqual(encounter_delta(1600, 1600, True, 15), 8)
        self.assertEqual(encounter_delta(1600, 1600, False, 15), -8)
        self.assertEqual(encounter_delta(1650, 1500, True, 16), 1)
        self.assertEqual(encounter_delta(1650, 1500, False, 16), -15)

    def test_build_projections_chronologically(self):
        projections = build_projections(self.conn, 1198, 16)
        self.assertEqual(len(projections), 1)
        item = projections[0]
        self.assertEqual(item["player_id"], 10)
        self.assertEqual(item["position"], "E1")
        self.assertNotIn("name", item)
        self.assertEqual(item["official_lpz"], 1600)
        self.assertEqual(item["projected_lpz"], 1616)
        self.assertEqual(item["delta"], 16)
        self.assertEqual([game["delta"] for game in item["games"]], [8, 8])
        self.assertEqual([game["starting_lpz"] for game in item["games"]], [1600, 1608])
        self.assertEqual([game["projected_lpz"] for game in item["games"]], [1608, 1616])
        self.assertEqual(item["games"][0]["game_id"], 100)
        self.assertEqual(item["games"][1]["game_id"], 101)
        self.assertEqual(item["games"][0]["encounters"], [{
            "opponent_id": 20, "opponent_position": "E1", "opponent_lpz": 1600, "win": True,
        }])
        self.assertEqual(item["games"][1]["encounters"], [{
            "opponent_id": 30, "opponent_position": "E2", "opponent_lpz": 1600, "win": True,
        }])
        self.assertNotIn("opponent_name", item["calculator"]["encounters"][0])
        self.assertEqual(item["calculator"]["starting_lpz"], 1600)
        self.assertEqual(len(item["calculator"]["encounters"]), 2)

    def test_recent_player_preset_keeps_all_matches_including_unknown_lpz(self):
        self.conn.execute("UPDATE matches SET away_lpz = NULL WHERE game_id = 101")
        self.conn.execute("UPDATE players SET current_lpz = NULL WHERE player_id = 30")
        rows = self.conn.execute("SELECT * FROM team_games ORDER BY game_date").fetchall()
        presets = build_recent_players(self.conn, rows, {1}, 16)
        self.assertEqual(len(presets), 1)
        preset = presets[0]
        self.assertEqual(preset["player_id"], 10)
        self.assertEqual(preset["position"], "E1")
        self.assertNotIn("name", preset)
        self.assertEqual(preset["calculator"]["starting_lpz"], 1600)
        encounters = preset["calculator"]["encounters"]
        self.assertEqual(len(encounters), 2)
        self.assertEqual(encounters[0]["opponent_position"], "E1")
        self.assertEqual(encounters[1]["opponent_position"], "E2")
        self.assertEqual(encounters[0]["opponent_lpz"], 1600)
        self.assertIsNone(encounters[1]["opponent_lpz"])
        self.assertEqual(preset["delta"], 8)  # only the known encounter contributes
        self.assertEqual(preset["projected_lpz"], 1608)

    def test_reconcile_partial_and_full_official_update(self):
        self.assertEqual(compute_player_targets(self.conn, 10, 1600, 16), [1608, 1616])
        self.assertEqual(reconcile_player_pending(self.conn, 10, 1600, 1600, 16), 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM lpz_pending WHERE player_id = 10").fetchone()[0], 2
        )

        # BETTV has published the first game only; the remaining game stays projected from 1608.
        self.conn.execute("UPDATE players SET current_lpz = 1608 WHERE player_id = 10")
        self.assertEqual(reconcile_player_pending(self.conn, 10, 1600, 1608, 16), 1)
        remaining = build_projections(self.conn, 1198, 16)
        self.assertEqual(remaining[0]["official_lpz"], 1608)
        self.assertEqual(remaining[0]["projected_lpz"], 1616)
        self.assertEqual(remaining[0]["delta"], 8)
        self.assertEqual([game["game_id"] for game in remaining[0]["games"]], [101])

        # Both games are now official: nothing is projected.
        self.conn.execute("UPDATE players SET current_lpz = 1616 WHERE player_id = 10")
        self.assertEqual(reconcile_player_pending(self.conn, 10, 1608, 1616, 16), 1)
        self.assertEqual(build_projections(self.conn, 1198, 16), [])

    def test_zero_net_projection_is_hidden_and_cleaned(self):
        # Make the second game a loss that exactly undoes the first win.
        self.conn.execute(
            "UPDATE matches SET home_sets = 1, away_sets = 3 WHERE game_id = 101"
        )
        self.assertEqual(compute_player_targets(self.conn, 10, 1600, 16), [1608, 1600])
        self.assertEqual(build_projections(self.conn, 1198, 16), [])
        # When BETTV computes a zero delta, the official LPZ stays 1600; the pending prefix is cleared.
        self.assertEqual(reconcile_player_pending(self.conn, 10, 1600, 1600, 16), 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lpz_pending").fetchone()[0], 0)

    def test_diverging_official_value_clears_projection(self):
        self.conn.execute("UPDATE players SET current_lpz = 1700 WHERE player_id = 10")
        self.assertEqual(reconcile_player_pending(self.conn, 10, 1600, 1700, 16), 2)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM lpz_pending WHERE player_id = 10").fetchone()[0], 0
        )


if __name__ == "__main__":
    unittest.main()
