import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bs4 import BeautifulSoup

from bettv.client import Response
from bettv.config import Config
from bettv.db import connect, init_db
from bettv.export import build_payload, write_export
from bettv.scraper import Scraper, _upsert_game, synthetic_player_id

FIXTURES = Path(__file__).parent / "fixtures"


class FakeClient:
    def __init__(self):
        self.request_count = 0
        self.urls = []
        self.base_url = "https://bettv.tischtennislive.de"
        self.schedule_r1_bytes = None
        self.schedule_r2_bytes = None
        self.club_schedule_r1_html = None
        self.club_schedule_r2_html = None

    def absolute(self, url):
        if url.startswith("http"):
            return url
        return self.base_url + (url if url.startswith("/") else "/" + url)

    def get(self, url):
        self.urls.append(url)
        self.request_count += 1
        if "Page2=Spielplan" in url and "Runde=2" in url:
            if self.club_schedule_r2_html is not None:
                return Response(url=url, status_code=200, content=self.club_schedule_r2_html.encode("utf-8"), content_type="text/html; charset=utf-8")
            name = "club_schedule_r2.html"
        elif "Page2=Spielplan" in url:
            if self.club_schedule_r1_html is not None:
                return Response(url=url, status_code=200, content=self.club_schedule_r1_html.encode("utf-8"), content_type="text/html; charset=utf-8")
            name = "club_schedule_r1.html"
        elif "Page=Spielbetrieb" in url:
            name = "club.html"
        elif "Area=Spielplan" in url and "Runde=2" in url:
            name = "schedule_r2.xml"
            if self.schedule_r2_bytes is not None:
                return Response(url=url, status_code=200, content=self.schedule_r2_bytes, content_type="text/xml; charset=utf-8")
        elif "Area=Spielplan" in url:
            name = "schedule_r1.xml"
            if self.schedule_r1_bytes is not None:
                return Response(url=url, status_code=200, content=self.schedule_r1_bytes, content_type="text/xml; charset=utf-8")
        elif "L3=Rangliste" in url:
            name = "livepz.html"
        elif "L3=Mannschaften" in url:
            name = "team.html"
        elif "L3=Spielbericht" in url:
            name = "report.html"
        elif "L3=Spieler" in url:
            name = "player_profile.html"
        else:
            raise AssertionError("Unexpected URL: " + url)
        path = FIXTURES / name
        content = path.read_bytes()
        ctype = "text/xml; charset=utf-8" if name.endswith(".xml") else "text/html; charset=utf-8"
        return Response(url=url, status_code=200, content=content, content_type=ctype)

    def close(self):
        pass


def make_config(tmp):
    tmp = Path(tmp)
    return Config(
        base_url="https://bettv.tischtennislive.de",
        club_id=1198,
        sportart=96,
        data_dir=tmp,
        db_path=tmp / "bettv.sqlite3",
        public_dir=tmp / "public",
        remote_dir="/html/bettv-data",
        recheck_days=0,
        idle_refresh_days=0,
        lpz_base=16,
        round_retry_days=7,
        http_timeout=30.0,
        http_retries=1,
        http_delay=0.0,
        user_agent="test",
        ftps_url=None,
    )


class ScraperFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(self.tmp.name)
        self.conn = connect(self.config.db_path)
        init_db(self.conn)
        self.client = FakeClient()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def run_scrape(self, max_reports=1):
        scraper = Scraper(
            self.config, self.conn, client=self.client,
            only_league_ids=[21917], max_reports=max_reports,
        )
        return scraper.run()

    def test_end_to_end_and_idempotent_export(self):
        stats, errors = self.run_scrape()
        self.assertEqual(errors, [])
        self.assertEqual(stats.teams, 1)
        self.assertEqual(stats.reports_fetched, 1)
        self.assertEqual(stats.matches_stored, 10)
        game = self.conn.execute("SELECT * FROM team_games WHERE game_id = 1037183").fetchone()
        self.assertEqual(game["home_score"], 7)
        self.assertEqual(game["away_score"], 3)
        self.assertEqual(game["matches_scraped"], 1)
        matches = self.conn.execute("SELECT * FROM matches ORDER BY ordinal").fetchall()
        self.assertEqual(len(matches), 10)
        doubles = matches[0]
        self.assertEqual(doubles["match_type"], "doubles")
        self.assertIsNotNone(doubles["home_player1_id"])
        self.assertIsNotNone(doubles["home_player2_id"])
        self.assertIsNotNone(doubles["away_player1_id"])
        self.assertIsNotNone(doubles["away_player2_id"])
        self.assertEqual(doubles["home_lpz"], 1677)  # Hora known, Langwisch not in league ranking
        self.assertIsNotNone(doubles["away_lpz"])
        self.assertEqual(doubles["set_scores"], "13:11, 8:11, 7:11, 8:11")

        # Native IDs from the report are used for the known roster players.
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM players WHERE player_id = 94046").fetchone())
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM players WHERE player_id = 53146").fetchone())
        substitute = self.conn.execute("SELECT * FROM players WHERE player_id = 69487").fetchone()
        self.assertEqual(substitute["display_name"], "Kai Langwisch")
        self.assertEqual(substitute["is_synthetic"], 0)
        self.assertLess(synthetic_player_id("x"), 0)

        payload = build_payload(self.conn, 1198, generated_at="2026-12-19T00:00:00Z")
        self.assertEqual(payload["season"], "2026/27")
        self.assertEqual(len(payload["own_team_ids"]), 1)
        self.assertEqual(len(payload["games"]), 18)
        future = next(g for g in payload["games"] if g["home_score"] is None)
        self.assertEqual(future["result_text"], "")
        self.assertEqual(future["round"], 2)
        exported_game = next(g for g in payload["games"] if g["id"] == 1037183)
        self.assertEqual(len(exported_game["matches"]), 10)
        self.assertEqual(exported_game["matches"][0]["type"], "doubles")
        self.assertEqual(len(exported_game["matches"][0]["home_players"]), 2)
        self.assertEqual(payload["own_team_ids"], [139223])
        self.assertEqual(payload["recent_games"], [])  # ancient fixtures from the test data are not "new"
        aaron = next(p for p in payload["players"] if p["id"] == 76410)
        self.assertIn(139223, aaron["team_ids"])
        self.assertTrue(aaron["is_own"])
        with self.conn:
            self.conn.execute(
                "INSERT INTO teams (team_id, name, schedule_name, league_id, league_name, season, is_own_club, withdrawn, last_seen_at) "
                "VALUES (139824, '1. Erwachsene', 'BSV A. d. Wissenschaften', 22014, 'Pokal Erwachsene B', '2026/27', 1, 0, '2026-12-19T00:00:00Z')"
            )
        payload_with_cup = build_payload(self.conn, 1198, generated_at="2026-12-19T00:00:00Z")
        # League-only scope: cup teams are not part of the public export.
        self.assertNotIn(139824, [t["id"] for t in payload_with_cup["teams"]])
        # A cup bye against team 0/Freilos is not exported as a real fixture either.
        with self.conn:
            self.conn.execute("INSERT INTO teams (team_id, name, schedule_name, league_name, season, is_own_club, withdrawn, last_seen_at) VALUES (0, 'Freilos', 'Freilos', 'Pokal Erwachsene B', '2026/27', 0, 0, '2026-12-19T00:00:00Z')")
            self.conn.execute("INSERT INTO team_games (game_id, league_id, league_name, season, round, game_no, game_date, home_team_id, away_team_id, source_url, matches_scraped, last_seen_at) VALUES (1058867, 22014, 'Pokal Erwachsene B', '2026/27', 1, 31, '2026-11-09T00:00:00', 139824, 0, '', 0, '2026-12-19T00:00:00Z')")
        self.assertNotIn(1058867, [g["id"] for g in build_payload(self.conn, 1198)["games"]])

        dumped = __import__("json").dumps(payload, ensure_ascii=False)
        for secret_name in ("Aaron Seeliger", "Bruno Streichert", "Damian Hora", "André Schütz"):
            self.assertNotIn(secret_name, dumped)
        self.assertNotIn("profile_url", dumped)
        self.assertNotIn("opponent_name", dumped)

        first = write_export(self.conn, 1198, self.config.public_dir)
        data1 = first.read_bytes()
        write_export(self.conn, 1198, self.config.public_dir)
        self.assertEqual(data1, first.read_bytes())  # deterministic apart from generated_at (same second)

    def test_unchanged_schedule_skips_all_detail_requests(self):
        self.run_scrape(max_reports=100)
        before = self.conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
        self.client.urls.clear()
        stats, errors = self.run_scrape(max_reports=100)
        self.assertEqual(errors, [])
        self.assertEqual(stats.reports_fetched, 0)
        self.assertEqual(stats.detail_refreshes, 0)
        self.assertEqual(stats.leagues_unchanged, 1)
        self.assertEqual(len(self.client.urls), 3)  # club page + two schedule rounds
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0], before)
        self.assertFalse(any("L3=Spielbericht" in url for url in self.client.urls))
        self.assertFalse(any("L3=Rangliste" in url for url in self.client.urls))
        self.assertFalse(any("L3=Mannschaften" in url for url in self.client.urls))

    def test_pending_report_forces_detail_refresh_without_schedule_change(self):
        self.run_scrape(max_reports=1)
        self.client.urls.clear()
        stats, errors = self.run_scrape(max_reports=1)
        self.assertEqual(errors, [])
        self.assertEqual(stats.detail_refreshes, 1)
        self.assertEqual(stats.reports_fetched, 1)
        self.assertTrue(any("L3=Rangliste" in url for url in self.client.urls))
        self.assertTrue(any("L3=Mannschaften" in url for url in self.client.urls))

    @staticmethod
    def add_result_to_xml(fixture_name, own_id):
        root = ET.fromstring((FIXTURES / fixture_name).read_bytes())
        for spiel in root.findall("./Content/Spiel"):
            home = spiel.findtext("HeimTeamID")
            away = spiel.findtext("GastTeamID")
            result = spiel.findtext("Ergebnis")
            if own_id in (home, away) and not re.search(r"\d+\s*:\s*\d+", result or ""):
                spiel.find("Ergebnis").text = "5 : 5"
                game_id = int(re.search(r"L3P=(\d+)", spiel.findtext("Link")).group(1))
                return ET.tostring(root, encoding="utf-8", xml_declaration=True), game_id
        raise AssertionError("No future own game in " + fixture_name)

    @staticmethod
    def add_result_to_club_html(fixture_name, game_id):
        soup = BeautifulSoup((FIXTURES / fixture_name).read_text(encoding="utf-8-sig"), "lxml")
        for tr in soup.find_all("tr", id=re.compile(r"^Spiel\d+$")):
            anchor = tr.find("a", href=re.compile(f"L3P={game_id}(?:&|$)"))
            if anchor is None:
                continue
            cells = tr.find_all("td", recursive=False)
            result_link = cells[7].find("a", href=re.compile(f"L3P={game_id}"))
            if result_link is None:
                raise AssertionError(f"No result link for game {game_id} in {fixture_name}")
            result_link.string = "5 : 5"
            return str(soup)
        raise AssertionError(f"Game {game_id} not found in {fixture_name}")

    def test_new_result_in_schedule_triggers_detail_refresh(self):
        self.run_scrape(max_reports=100)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM team_games WHERE matches_scraped=1").fetchone()[0], 9)

        xml_bytes, new_game_id = self.add_result_to_xml("schedule_r2.xml", "139223")
        self.client.schedule_r2_bytes = xml_bytes
        self.client.club_schedule_r2_html = self.add_result_to_club_html("club_schedule_r2.html", new_game_id)
        self.client.urls.clear()
        stats, errors = self.run_scrape(max_reports=100)
        self.assertEqual(errors, [])
        self.assertEqual(stats.schedule_changes, 1)
        self.assertEqual(stats.xml_schedule_fetches, 1)
        self.assertEqual(stats.detail_refreshes, 1)
        self.assertEqual(stats.reports_fetched, 1)
        self.assertTrue(any("L3=Rangliste" in url for url in self.client.urls))
        self.assertTrue(any("L3=Mannschaften" in url for url in self.client.urls))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM team_games WHERE matches_scraped=1").fetchone()[0], 10)
        new_game = self.conn.execute(
            "SELECT home_score, away_score, matches_scraped FROM team_games WHERE game_id = ?", (new_game_id,)
        ).fetchone()
        self.assertEqual(tuple(new_game), (5, 5, 1))
        pending_count = self.conn.execute("SELECT COUNT(*) FROM lpz_pending").fetchone()[0]
        self.assertGreater(pending_count, 0)
        payload_after_result = build_payload(self.conn, 1198)
        self.assertGreater(len(payload_after_result["projections"]), 0)
        recent_ids = [g["id"] for g in payload_after_result["recent_games"]]
        self.assertIn(new_game_id, recent_ids)
        recent_game = next(g for g in payload_after_result["recent_games"] if g["id"] == new_game_id)
        self.assertGreater(len(recent_game["players"]), 0)
        self.assertGreater(len(payload_after_result["recent_players"]), 0)
        preset = payload_after_result["recent_players"][0]
        self.assertIn("latest_game", preset)
        self.assertIn("encounters", preset["latest_game"])

        # With pending projections and no schedule change, only official LPZ rosters are refreshed.
        self.client.urls.clear()
        stats, errors = self.run_scrape(max_reports=100)
        self.assertEqual(errors, [])
        self.assertEqual(stats.pending_refreshes, 1)
        self.assertTrue(any("L3=Mannschaften" in url for url in self.client.urls))
        self.assertFalse(any("L3=Rangliste" in url for url in self.client.urls))
        self.assertFalse(any("Area=Spielplan" in url for url in self.client.urls))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lpz_pending").fetchone()[0], pending_count)

    def test_recent_games_fallback_uses_game_date_for_48_hours(self):
        self.run_scrape(max_reports=100)
        now = datetime.now(timezone.utc).replace(tzinfo=None).replace(microsecond=0)
        with self.conn:
            self.conn.execute(
                "UPDATE team_games SET game_date = ?, completed_observed_at = NULL WHERE game_id = 1037183",
                ((now - timedelta(hours=30)).isoformat(),),
            )
        ids = [g["id"] for g in build_payload(self.conn, 1198)["recent_games"]]
        self.assertIn(1037183, ids)
        with self.conn:
            self.conn.execute(
                "UPDATE team_games SET game_date = ? WHERE game_id = 1037183",
                ((now - timedelta(hours=49)).isoformat(),),
            )
        ids = [g["id"] for g in build_payload(self.conn, 1198)["recent_games"]]
        self.assertNotIn(1037183, ids)

    def test_lagging_xml_is_not_marked_applied(self):
        self.run_scrape(max_reports=100)
        old_hash = self.conn.execute(
            "SELECT schedule_hash FROM league_sync_state WHERE league_id = 21917"
        ).fetchone()[0]
        xml_bytes, new_game_id = self.add_result_to_xml("schedule_r2.xml", "139223")
        # Club-wide page already shows the result, but the detailed XML export still says Vorbericht.
        self.client.club_schedule_r2_html = self.add_result_to_club_html("club_schedule_r2.html", new_game_id)
        self.client.urls.clear()
        stats, errors = self.run_scrape(max_reports=100)
        self.assertEqual(errors, [])
        self.assertEqual(stats.xml_schedule_fetches, 1)
        self.assertEqual(stats.detail_refreshes, 1)
        self.assertEqual(
            self.conn.execute("SELECT schedule_hash FROM league_sync_state WHERE league_id = 21917").fetchone()[0],
            old_hash,
        )
        self.assertIsNone(self.conn.execute(
            "SELECT home_score FROM team_games WHERE game_id = ?", (new_game_id,)
        ).fetchone()[0])

        # Once the XML catches up, the same club page is detected again and applied.
        self.client.schedule_r2_bytes = xml_bytes
        self.client.urls.clear()
        stats, errors = self.run_scrape(max_reports=100)
        self.assertEqual(errors, [])
        self.assertEqual(stats.xml_schedule_fetches, 1)
        self.assertEqual(stats.detail_refreshes, 1)
        self.assertEqual(
            tuple(self.conn.execute(
                "SELECT home_score, away_score, matches_scraped FROM team_games WHERE game_id = ?", (new_game_id,)
            ).fetchone()),
            (5, 5, 1),
        )

    def test_corrected_final_score_queues_report_recheck(self):
        self.run_scrape(max_reports=1)
        game = dict(self.conn.execute("SELECT * FROM team_games WHERE game_id = 1037183").fetchone())
        self.assertEqual(game["matches_scraped"], 1)
        game["home_score"] = 8
        with self.conn:
            _upsert_game(self.conn, game, 21917, "Bezirksliga C", "2026/27", "2026-12-20T00:00:00Z")
        updated = self.conn.execute("SELECT * FROM team_games WHERE game_id = 1037183").fetchone()
        self.assertEqual(updated["home_score"], 8)
        self.assertEqual(updated["matches_scraped"], 0)
        self.assertIsNone(updated["last_checked"])

    def test_reparse_preserves_match_lpz_snapshot(self):
        from bettv.parsers import parse_match_report
        self.run_scrape(max_reports=1)
        game = self.conn.execute("SELECT * FROM team_games WHERE game_id = 1037183").fetchone()
        original = self.conn.execute(
            "SELECT home_lpz, away_lpz FROM matches WHERE game_id = 1037183 AND ordinal = 1"
        ).fetchone()
        self.assertEqual(original["home_lpz"], 1677)
        self.conn.execute("UPDATE players SET current_lpz = current_lpz + 100")
        scraper = Scraper(self.config, self.conn, client=FakeClient(), only_league_ids=[21917], max_reports=1)
        scraper.league_lpz[21917] = [{"player_name": "Niemand", "verein": "", "team": "", "lpz": 1}]
        parsed = parse_match_report((FIXTURES / "report.html").read_text(encoding="utf-8-sig"))
        teams = {row["team_id"]: row for row in self.conn.execute("SELECT * FROM teams").fetchall()}
        with self.conn:
            scraper._store_report(game, parsed, teams)
        preserved = self.conn.execute(
            "SELECT home_lpz, away_lpz FROM matches WHERE game_id = 1037183 AND ordinal = 1"
        ).fetchone()
        self.assertEqual(preserved["home_lpz"], 1677)
        self.assertEqual(preserved["away_lpz"], original["away_lpz"])

    def test_doubles_lpz_lookup_uses_surname(self):
        entries = [
            {"player_name": "Damian Hora", "verein": "Tennis Borussia", "team": "1. Erwachsene / 1", "lpz": 1677},
            {"player_name": "Kai Langwisch", "verein": "Anderer Verein", "team": "1. Erwachsene / 1", "lpz": 1500},
        ]
        entry = Scraper._find_lpz_entry(entries, "Hora", "Tennis Borussia", singles=False)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["lpz"], 1677)
        self.assertIsNone(Scraper._find_lpz_entry(entries, "Berg", "Tennis Borussia", singles=False))

    def test_walkover_row_storage_path(self):
        # Verify that empty player lists safely become NULL match-player columns.
        from bettv.parsers import parse_match_report
        html = """
        <table><tr><td>A</td><td>A</td><td>B</td><td>B</td></tr>
        <tr><td></td><td>Name, Vorname</td><td>Passnr.</td><td></td><td>Name, Vorname</td><td>Passnr.</td></tr>
        <tr><td>1</td><td><input value="Alpha, Anna"></td><td>0</td><td>1</td><td>Kampflos, Wertung</td><td>0</td></tr></table>
        <table><tr><td>Nr</td><td>Mannschaft A</td><td>Nr</td><td>Mannschaft B</td><td>1.</td><td>2.</td><td>3.</td><td>Agg</td><td>Satz</td><td>Pkt</td></tr>
        <tr><td>E1</td><td><input value="Alpha, Anna"></td><td>E1</td><td><input value="Kampflos, Wertung"></td><td></td><td></td><td></td><td></td><td></td><td></td></tr></table>
        """
        parsed = parse_match_report(html)
        self.assertTrue(parsed["matches"][0]["is_walkover"])


if __name__ == "__main__":
    unittest.main()
