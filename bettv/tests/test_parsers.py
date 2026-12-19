import unittest
from pathlib import Path

from bettv.parsers import (
    clubs_match,
    is_cup_league_name,
    parse_club_schedule_plan,
    parse_club_teams,
    parse_league_lpz_html,
    parse_match_report,
    parse_player_profile_lpz,
    parse_schedule_xml,
    parse_team_page,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8-sig")


class ParserTests(unittest.TestCase):
    def test_club_teams(self):
        teams, season = parse_club_teams(fixture("club.html"))
        self.assertEqual(season, "2026/27")
        self.assertEqual(len(teams), 17)
        first = teams[0]
        self.assertEqual(first["team_id"], 139223)
        self.assertEqual(first["league_id"], 21917)
        self.assertEqual(first["name"], "1. Erwachsene")
        self.assertEqual(first["league_name"], "Bezirksliga C")

    def test_player_profile_lpz(self):
        self.assertEqual(parse_player_profile_lpz(fixture("player_profile.html")), 1548)

    def test_team_roster(self):
        parsed = parse_team_page(fixture("team.html"))
        self.assertFalse(parsed["withdrawn"])
        roster = {p["player_id"]: p for p in parsed["roster"]}
        self.assertEqual(len(roster), 5)
        self.assertEqual(roster[94046]["display_name"], "Bruno Streichert")
        self.assertEqual(roster[94046]["lpz"], 1627)
        self.assertEqual(roster[76410]["lpz"], 1659)

    def test_withdrawn_team(self):
        parsed = parse_team_page(fixture("withdrawn_team.html"))
        self.assertTrue(parsed["withdrawn"])
        self.assertEqual(len(parsed["roster"]), 4)

    def test_cup_league_detection(self):
        self.assertTrue(is_cup_league_name("Pokal Erwachsene B"))
        self.assertFalse(is_cup_league_name("Bezirksliga C"))

    def test_club_name_normalization(self):
        self.assertTrue(clubs_match("SV Lichtenberg 47 II", "SV Lichtenberg 47 e.V."))
        self.assertTrue(clubs_match("Olympischer SC II", "Olympischer SC"))
        self.assertTrue(clubs_match("TTC Blau-Gold V", "TTC Blau-Gold e.V."))
        self.assertFalse(clubs_match("SV Motor Wildau", "TTC Blau-Gold e.V."))

    def test_club_wide_schedule_pages(self):
        r1 = parse_club_schedule_plan(fixture("club_schedule_r1.html"))
        r2 = parse_club_schedule_plan(fixture("club_schedule_r2.html"))
        self.assertEqual(len(r1), 104)
        self.assertEqual(len(r2), 85)
        self.assertEqual(len({g["game_id"] for g in r1 + r2}), 189)
        completed = next(g for g in r1 if g["game_id"] == 1037183)
        self.assertEqual(completed["league_id"], 21917)
        self.assertEqual(completed["game_date"], "2026-09-10T19:15:00")
        self.assertEqual((completed["home_score"], completed["away_score"]), (7, 3))
        future = next(g for g in r2 if g["game_id"] == 1039424)
        self.assertEqual(future["home_name"], "5. Erwachsene")
        self.assertEqual(future["away_name"], "SSV Friedrichshain 6")
        self.assertEqual(future["game_date"], "2027-01-04T19:30:00")
        self.assertIsNone(future["home_score"])
        self.assertEqual(future["result_text"], "")

    def test_schedule_xml(self):
        parsed = parse_schedule_xml((FIXTURES / "schedule_r1.xml").read_bytes())
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["league_name"], "Bezirksliga C")
        self.assertEqual(parsed["season"], "2026/27")
        self.assertEqual(len(parsed["games"]), 45)
        game = next(g for g in parsed["games"] if g["game_id"] == 1037183)
        self.assertEqual(game["home_team_id"], 139518)
        self.assertEqual(game["away_team_id"], 139223)
        self.assertEqual((game["home_score"], game["away_score"]), (7, 3))
        parsed_round2 = parse_schedule_xml((FIXTURES / "schedule_r2.xml").read_bytes())
        future = next(g for g in parsed_round2["games"] if g["home_score"] is None)
        self.assertEqual(future["result_text"], "")

    def test_league_lpz_html(self):
        entries = parse_league_lpz_html(fixture("livepz.html"))
        self.assertEqual(len(entries), 46)
        self.assertEqual(entries[0]["player_name"], "Marcel Nikolov")
        self.assertEqual(entries[0]["verein"], "Olympischer SC")
        self.assertEqual(entries[0]["lpz"], 1817)

    def test_match_report(self):
        parsed = parse_match_report(fixture("report.html"))
        home = {p["position"]: p for p in parsed["roster"]["home"]}
        away = {p["position"]: p for p in parsed["roster"]["away"]}
        self.assertEqual(home["1"]["player_id"], 53146)
        self.assertEqual(home["1"]["display_name"], "Damian Hora")
        self.assertEqual(away["1"]["player_id"], 94046)
        self.assertEqual(len(parsed["matches"]), 10)
        first = parsed["matches"][0]
        self.assertEqual(first["match_type"], "doubles")
        self.assertEqual(first["home_names"], ["Hora", "Langwisch"])
        self.assertEqual(first["away_names"], ["Seeliger", "Kecks"])
        self.assertEqual((first["home_sets"], first["away_sets"]), (1, 3))
        self.assertEqual(first["set_scores"], "13:11, 8:11, 7:11, 8:11")
        third = parsed["matches"][2]  # E1 vs E2, five sets
        self.assertEqual((third["home_names"], third["away_names"]), (["Hora, Damian"], ["Seeliger, Aaron"]))
        self.assertEqual((third["home_sets"], third["away_sets"]), (2, 3))
        self.assertEqual(third["set_scores"], "11:9, 7:11, 5:11, 11:9, 11:13")

    def test_two_player_walkover_report(self):
        html = """
        <table>
          <tr><td>A</td><td>Team A</td><td>B</td><td>Team B</td></tr>
          <tr><td></td><td>Name, Vorname</td><td>Passnr.</td><td></td><td>Name, Vorname</td><td>Passnr.</td></tr>
          <tr><td>1</td><td><input value="Alpha, Anna"></td><td>0</td><td>1</td><td>Kampflos, Wertung</td><td>0</td></tr>
          <tr><td>2</td><td><input value="Beta, Bea"></td><td>0</td><td>2</td><td>Kampflos, Wertung</td><td>0</td></tr>
        </table>
        <table>
          <tr><td>Nr</td><td>Mannschaft A</td><td>Nr</td><td>Mannschaft B</td><td>1.</td><td>2.</td><td>3.</td><td>Agg</td><td>Satz</td><td>Pkt</td></tr>
          <tr><td>D1</td><td><input value="Alpha/Beta"></td><td>D1</td><td><input value="Kampflos/Kampflos"></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
          <tr><td>E1</td><td><input value="Alpha, Anna"></td><td>E2</td><td><input value="Kampflos, Wertung"></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
        </table>
        """
        parsed = parse_match_report(html)
        self.assertEqual(len(parsed["matches"]), 2)
        self.assertTrue(parsed["matches"][0]["is_walkover"])
        self.assertEqual(parsed["matches"][0]["home_names"], [])
        self.assertEqual(parsed["matches"][1]["away_names"], [])
        self.assertEqual(len(parsed["matches"]), 2)


if __name__ == "__main__":
    unittest.main()
