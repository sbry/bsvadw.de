"""Parsers for the TischtennisLive HTML and XML documents used by the scraper."""
from __future__ import annotations

import hashlib
import re
import unicodedata
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from .client import is_not_available_text


def clean_space(value: Optional[str]) -> str:
    return " ".join((value or "").replace("\xa0", " ").split())


def is_cup_league_name(value: Optional[str]) -> bool:
    return clean_space(value).lower().startswith("pokal")


def normalize_key(value: str) -> str:
    value = (value or "").replace("ß", "ss").replace("ẞ", "SS")
    value = unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def normalize_season(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    match = re.search(r"(\d{2,4})\s*/\s*(\d{2,4})", value)
    if not match:
        return None
    first, second = match.group(1), match.group(2)
    if len(first) == 2:
        first = "20" + first
    if len(second) == 2:
        second = first[:2] + second
    return f"{first}/{second[-2:]}"


def parse_league_title(title: str) -> Tuple[str, Optional[str]]:
    title = clean_space(title)
    match = re.match(r"^(.*?)\s*\((\d{2,4}/\d{2,4})\)\s*$", title)
    if not match:
        return title, None
    return match.group(1).strip(), normalize_season(match.group(2))


def parse_score(value: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    if not value:
        return None, None
    match = re.search(r"(\d+)\s*:\s*(\d+)", value)
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def parse_int(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    match = re.search(r"-?\d+", clean_space(value))
    return int(match.group(0)) if match else None


def parse_player_name(raw: str) -> Tuple[str, str]:
    """Return (source-style 'Last, First', display-style 'First Last')."""
    raw = clean_space(raw)
    if not raw:
        return "", ""
    if "," in raw:
        last, first = [clean_space(part) for part in raw.split(",", 1)]
        canonical = f"{last}, {first}" if first else last
        display = f"{first} {last}".strip() if first else last
        return canonical, display
    # Doubles pair input is handled before this function. A bare surname stays bare.
    return raw, raw


def player_surname(value: str) -> str:
    value = clean_space(value)
    if "," in value:
        value = value.split(",", 1)[0]
    value = value.split("/", 1)[0]
    return clean_space(value)


_ROMAN_SUFFIXES = ("viii", "vii", "iii", "ii", "iv", "vi", "ix", "v")


def club_root(value: str) -> str:
    """Normalize a club name and remove a trailing team numeral (II, III, ...)."""
    key = normalize_key(value)
    changed = True
    while changed:
        changed = False
        for suffix in _ROMAN_SUFFIXES:
            # Avoid reducing short club names such as "SV" by stripping their final V.
            if key.endswith(suffix) and len(key) - len(suffix) >= 4:
                key = key[: -len(suffix)]
                changed = True
                break
    return key


def clubs_match(team_name: str, verein: str) -> bool:
    a, b = club_root(team_name), club_root(verein)
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def _direct_cells(row) -> List[Any]:
    return row.find_all(["td", "th"], recursive=False)


def _cell_text(cell) -> str:
    inp = cell.find("input")
    if inp is not None and inp.get("value") is not None:
        return clean_space(inp.get("value"))
    return clean_space(cell.get_text(" ", strip=True))


def parse_club_teams(html: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Parse the club overview: published teams and the season."""
    soup = _soup(html)
    season = None
    for table in soup.find_all("table"):
        text = clean_space(table.get_text(" ", strip=True))
        match = re.search(r"Saison\s+(\d{4}/\d{4})", text)
        if match:
            season = normalize_season(match.group(1))
            break

    teams: List[Dict[str, Any]] = []
    seen = set()
    for anchor in soup.find_all("a", href=True):
        if "Zum Team" not in clean_space(anchor.get_text(" ", strip=True)):
            continue
        href = anchor["href"].replace("&amp;", "&")
        query = parse_qs(urlparse(href).query)
        if query.get("L3") != ["Mannschaften"]:
            continue
        league_values = query.get("L2P") or []
        team_values = query.get("L3P") or []
        if not league_values or not team_values:
            continue
        try:
            league_id, team_id = int(league_values[0]), int(team_values[0])
        except ValueError:
            continue
        if team_id in seen:
            continue
        row = anchor.find_parent("tr")
        cells = [_cell_text(c) for c in _direct_cells(row)] if row else []
        name = cells[1] if len(cells) > 1 and cells[1] else f"Team {team_id}"
        league_name = cells[2] if len(cells) > 2 else ""
        seen.add(team_id)
        teams.append(
            {
                "team_id": team_id,
                "league_id": league_id,
                "name": name,
                "league_name": league_name,
                "season": season,
            }
        )
    return teams, season


def _parse_team_roster_table(table) -> List[Dict[str, Any]]:
    header_idx = None
    player_idx = None
    lpz_idx = None
    rows = table.find_all("tr")
    for idx, tr in enumerate(rows):
        cells = [_cell_text(c) for c in _direct_cells(tr)]
        lowered = [clean_space(c).lower() for c in cells]
        if any(c.startswith("spieler") for c in lowered) and any(c.startswith("livepz") for c in lowered):
            header_idx = idx
            for col, cell in enumerate(lowered):
                if cell == "spieler":
                    player_idx = col
                if cell.startswith("livepz"):
                    lpz_idx = col
            break
    if header_idx is None or player_idx is None or lpz_idx is None:
        return []

    found: Dict[int, Dict[str, Any]] = {}
    for tr in rows[header_idx + 1 :]:
        tds = _direct_cells(tr)
        if len(tds) <= max(player_idx, lpz_idx):
            continue
        player_cell = tds[player_idx]
        anchor = player_cell.find("a", href=True)
        if anchor is None:
            continue
        href = anchor["href"].replace("&amp;", "&")
        query = parse_qs(urlparse(href).query)
        if query.get("L3") != ["Spieler"]:
            continue
        values = query.get("L3P") or []
        if not values:
            continue
        try:
            player_id = int(values[0])
        except ValueError:
            continue
        raw_name = clean_space(anchor.get_text(" ", strip=True))
        if not raw_name or raw_name.lower() == "gesamt":
            continue
        canonical, display = parse_player_name(raw_name)
        lpz = parse_int(_cell_text(tds[lpz_idx]))
        if lpz is not None and lpz <= 0:
            lpz = None
        position = " ".join(
            text for text in (_cell_text(td) for td in tds[:player_idx]) if text
        )
        previous = found.get(player_id)
        candidate = {
            "player_id": player_id,
            "name": canonical,
            "display_name": display,
            "lpz": lpz,
            "position": position,
        }
        if previous is None or (previous.get("lpz") is None and lpz is not None):
            found[player_id] = candidate
    return list(found.values())


def parse_team_page(html: str) -> Dict[str, Any]:
    """Parse a team page: current roster (native IDs + LPZ) and withdrawal state."""
    soup = _soup(html)
    page_text = clean_space(soup.get_text(" ", strip=True)).lower()
    withdrawn = "zurückgezogen" in page_text or "zurueckgezogen" in page_text
    roster: Dict[int, Dict[str, Any]] = {}
    for table in soup.find_all("table"):
        for entry in _parse_team_roster_table(table):
            previous = roster.get(entry["player_id"])
            if previous is None or (previous.get("lpz") is None and entry.get("lpz") is not None):
                roster[entry["player_id"]] = entry
    return {"withdrawn": withdrawn, "roster": list(roster.values())}


def parse_xml_root(content: bytes, expected_root: Optional[str] = None) -> Optional[ET.Element]:
    """Parse XML; return None for TischtennisLive's plain-text 'not available' replies."""
    text = content.decode("utf-8-sig", errors="replace")
    if is_not_available_text(text):
        return None
    stripped = text.lstrip()
    if not stripped.startswith("<?xml") and not stripped.startswith("<"):
        raise ValueError(f"Expected XML, got: {clean_space(text)[:120]!r}")
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid XML: {exc}") from exc
    if expected_root and root.tag != expected_root:
        # TischtennisLive uses an envelope with the useful root or returns an error element.
        if root.find(".//" + expected_root) is None:
            raise ValueError(f"Unexpected XML root <{root.tag}>, wanted <{expected_root}>")
    return root


def _root_text(root: ET.Element, tag: str) -> Optional[str]:
    value = root.findtext(tag)
    return clean_space(value) if value is not None else None


def parse_schedule_xml(content: bytes) -> Optional[Dict[str, Any]]:
    """Parse a Spielplan XML export. Returns None when the round is not published."""
    root = parse_xml_root(content, "Spielplan")
    if root is None:
        return None
    if root.tag == "Spielplan":
        schedule = root
    else:
        schedule = root.find(".//Spielplan")
        if schedule is None:
            raise ValueError("Spielplan element missing")

    league_name, season = parse_league_title(_root_text(schedule, "Liga") or "")
    games: List[Dict[str, Any]] = []
    content_node = schedule.find("Content")
    if content_node is None:
        return {"league_name": league_name, "season": season, "games": games}

    for node in content_node.findall("Spiel"):
        home_name = clean_space(node.findtext("Heimmannschaft"))
        away_name = clean_space(node.findtext("Gastmannschaft"))
        try:
            home_id = int(clean_space(node.findtext("HeimTeamID")))
            away_id = int(clean_space(node.findtext("GastTeamID")))
        except (TypeError, ValueError):
            continue
        link = clean_space(node.findtext("Link"))
        match = re.search(r"L3P=(\d+)", link)
        if match:
            game_id = int(match.group(1))
        else:
            # A stable negative ID keeps idempotency even if a future fixture lacks a link.
            key = f"{_root_text(schedule, 'Liga')}|{node.findtext('Nr')}|{node.findtext('Datum')}|{home_id}|{away_id}"
            digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:15]
            game_id = -(int(digest, 16) + 1)
        result_text = clean_space(node.findtext("Ergebnis"))
        home_score, away_score = parse_score(result_text)
        if home_score is None or away_score is None:
            # Future fixtures may carry placeholders such as "Vorbericht" instead of a score.
            result_text = ""
        games.append(
            {
                "game_id": game_id,
                "game_no": parse_int(node.findtext("Nr")),
                "game_date": clean_space(node.findtext("Datum")),
                "home_team_id": home_id,
                "home_team_name": home_name,
                "away_team_id": away_id,
                "away_team_name": away_name,
                "home_score": home_score,
                "away_score": away_score,
                "result_text": result_text,
                "venue": clean_space(node.findtext("SpSt")),
                "source_url": link,
            }
        )
    return {"league_name": league_name, "season": season, "games": games}


def parse_club_schedule_plan(html: str) -> List[Dict[str, Any]]:
    """Parse the club-wide Spielplan page (all BSV teams for one Saison/Runde).

    Unlike a league Spielplan XML, this page already covers every BSV team in one
    request. It is used for cheap change detection; detailed league XML is fetched
    only for leagues whose rows on this page changed.
    """
    soup = _soup(html)
    candidates = []
    for table in soup.find_all("table"):
        # Skip wrapper tables; the real fixture table is the innermost one.
        if table.find("table") is not None:
            continue
        data_rows = [
            tr for tr in table.find_all("tr")
            if re.match(r"^Spiel\d+$", tr.get("id", "") or "")
        ]
        if data_rows:
            candidates.append((len(data_rows), table, data_rows))
    if not candidates:
        # A round with no fixtures can legitimately contain only headers.
        if "Heimmannschaft" in html and "Gastmannschaft" in html:
            return []
        raise ValueError("Club-wide Spielplan table not found")
    _, _, data_rows = max(candidates, key=lambda item: item[0])

    games: List[Dict[str, Any]] = []
    for tr in data_rows:
        tds = _direct_cells(tr)
        if len(tds) < 8:
            continue
        texts = [_cell_text(td) for td in tds]
        league_label, _weekday, date_text, marker, time_text, home_name, away_name = texts[:7]
        result_text = texts[7] if len(texts) > 7 else ""
        date_match = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{2,4})", date_text)
        if not date_match:
            continue
        day, month, year = date_match.groups()
        year = "20" + year if len(year) == 2 else year
        time_match = re.match(r"^(\d{1,2}):(\d{2})$", time_text)
        hour, minute = time_match.groups() if time_match else ("0", "0")
        iso_date = f"{year}-{int(month):02d}-{int(day):02d}T{int(hour):02d}:{minute}:00"

        anchor = tr.find("a", href=re.compile(r"L3P=\d+"))
        if anchor is None:
            continue
        href = anchor["href"].replace("&amp;", "&")
        query = parse_qs(urlparse(href).query)
        league_values = query.get("L2P") or []
        game_values = query.get("L3P") or []
        if not league_values or not game_values:
            continue
        try:
            league_id = int(league_values[0])
            game_id = int(game_values[0])
        except ValueError:
            continue
        home_score, away_score = parse_score(result_text)
        games.append(
            {
                "league_id": league_id,
                "league_label": league_label,
                "game_id": game_id,
                "game_date": iso_date,
                "marker": marker,
                "home_name": home_name,
                "away_name": away_name,
                "home_score": home_score,
                "away_score": away_score,
                "result_text": result_text if home_score is not None and away_score is not None else "",
                "source_url": href,
            }
        )
    return games


def parse_player_profile_lpz(html: str) -> int:
    """Read the current LivePZ value from a BETTV player profile page."""
    soup = _soup(html)
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        header_idx = None
        livepz_idx = None
        for idx, tr in enumerate(rows):
            cells = [_cell_text(c) for c in _direct_cells(tr)]
            lowered = [cell.lower() for cell in cells]
            if "mannschaft" in lowered and "livepz" in lowered:
                header_idx = idx
                livepz_idx = lowered.index("livepz")
                break
        if header_idx is None:
            continue
        for tr in rows[header_idx + 1 :]:
            tds = _direct_cells(tr)
            if len(tds) <= livepz_idx:
                continue
            lpz = parse_int(_cell_text(tds[livepz_idx]))
            if lpz is not None and lpz > 0:
                return lpz
    raise ValueError("No LivePZ value found on player profile")


def _lpz_entries_from_xml(content: bytes) -> Optional[List[Dict[str, Any]]]:
    root = parse_xml_root(content, "Einzelrangliste")
    if root is None:
        return None
    entries: List[Dict[str, Any]] = []
    for node in root.findall(".//Content//Eintrag"):
        player = clean_space(node.findtext("Spieler"))
        lpz = parse_int(node.findtext("Wert"))
        if not player or lpz is None:
            continue
        entries.append(
            {
                "player_name": player,
                "verein": clean_space(node.findtext("Verein")),
                "team": clean_space(node.findtext("Team")),
                "lpz": lpz,
            }
        )
    return entries


def parse_league_lpz_html(html: str) -> List[Dict[str, Any]]:
    """Parse the current LivePZ ranking HTML table for a league."""
    soup = _soup(html)
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        header_map: Dict[str, int] = {}
        header_row_idx = None
        for idx, tr in enumerate(rows):
            cells = [_cell_text(c) for c in _direct_cells(tr)]
            lowered = [c.lower() for c in cells]
            if "platz" in lowered and "spieler" in lowered and "punktzahl" in lowered:
                header_map = {name: col for col, name in enumerate(lowered) if name}
                header_row_idx = idx
                break
        if header_row_idx is None:
            continue
        entries: List[Dict[str, Any]] = []
        for tr in rows[header_row_idx + 1 :]:
            tds = _direct_cells(tr)
            if len(tds) <= max(header_map.get("punktzahl", 0), header_map.get("spieler", 0)):
                continue
            player = _cell_text(tds[header_map["spieler"]])
            lpz = parse_int(_cell_text(tds[header_map["punktzahl"]]))
            if not player or lpz is None:
                continue
            # Ranking table columns: Platz, (icon), Spieler, Verein, Mannschaft, Punktzahl.
            # Some layouts omit the icon cell, so derive the optional columns from the end.
            lpz_col = header_map["punktzahl"]
            team_col = header_map.get("mannschaft")
            verein_col = header_map.get("verein")
            if team_col is None:
                team_col = lpz_col - 1
            if verein_col is None:
                verein_col = lpz_col - 2
            team = _cell_text(tds[team_col]) if 0 <= team_col < len(tds) else ""
            verein = _cell_text(tds[verein_col]) if 0 <= verein_col < len(tds) else ""
            entries.append(
                {
                    "player_name": player,
                    "verein": verein,
                    "team": team,
                    "lpz": lpz,
                }
            )
        return entries
    raise ValueError("LivePZ ranking table not found")


def _extract_roster_slot(cell) -> Optional[Dict[str, Any]]:
    raw = _cell_text(cell)
    if not raw or raw.lower().startswith("kampflos"):
        return None
    player_id = None
    # onclick is not text, so inspect attributes directly.
    onclick = cell.get("onclick", "") if hasattr(cell, "get") else ""
    match = re.search(r"L3P=(\d+)", onclick)
    if match:
        player_id = int(match.group(1))
    if player_id == 0:
        player_id = None
    canonical, display = parse_player_name(raw)
    return {"player_id": player_id, "name": canonical, "display_name": display, "raw_name": raw}


def parse_match_report(html: str) -> Dict[str, Any]:
    """Parse roster and individual match rows from a Spielbericht page."""
    soup = _soup(html)
    roster: Dict[str, List[Dict[str, Any]]] = {"home": [], "away": []}

    # The team roster header is "Name, Vorname | Passnr." and appears once in the real table.
    for tr in soup.find_all("tr"):
        cells = _direct_cells(tr)
        texts = [_cell_text(c).lower() for c in cells]
        if len(cells) < 6:
            continue
        if not (
            "name, vorname" in texts[1]
            and texts[2].startswith("passnr")
            and "name, vorname" in texts[4]
            and texts[5].startswith("passnr")
        ):
            continue
        # This is the header row. Roster rows are the following rows of the same table.
        table = tr.find_parent("table")
        if table is None:
            continue
        row_index = table.find_all("tr").index(tr)
        for data_tr in table.find_all("tr")[row_index + 1 :]:
            tds = _direct_cells(data_tr)
            if len(tds) < 6:
                continue
            pos_a = _cell_text(tds[0])
            pos_b = _cell_text(tds[3])
            if not pos_a and not pos_b:
                continue
            a = _extract_roster_slot(tds[1])
            b = _extract_roster_slot(tds[4])
            if a:
                a["position"] = pos_a
                roster["home"].append(a)
            if b:
                b["position"] = pos_b
                roster["away"].append(b)
        break

    matches: List[Dict[str, Any]] = []
    match_table_found = False
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        header_idx = None
        satz_idx = None
        pkt_idx = None
        for idx, tr in enumerate(rows):
            texts = [_cell_text(c) for c in _direct_cells(tr)]
            lowered = [t.lower() for t in texts]
            if len(texts) >= 8 and lowered[0] == "nr" and "mannschaft a" in lowered and "mannschaft b" in lowered:
                header_idx = idx
                if "satz" in lowered:
                    satz_idx = lowered.index("satz")
                if "pkt" in lowered:
                    pkt_idx = lowered.index("pkt")
                break
        if header_idx is None:
            continue
        match_table_found = True
        for tr in rows[header_idx + 1 :]:
            tds = _direct_cells(tr)
            if len(tds) < 8:
                continue
            home_code = _cell_text(tds[0])
            away_code = _cell_text(tds[2])
            if not re.match(r"^[DE]\d+[A-Za-z]?$", home_code) or not re.match(r"^[DE]\d+[A-Za-z]?$", away_code):
                continue
            home_raw = _cell_text(tds[1])
            away_raw = _cell_text(tds[3])
            walkover = "kampflos" in (home_raw + " " + away_raw).lower()
            set_scores: List[str] = []
            if satz_idx is not None:
                for td in tds[4 : max(4, satz_idx - 1)]:
                    value = _cell_text(td)
                    if re.match(r"^\d+\s*:\s*\d+$", value):
                        set_scores.append(value.replace(" ", ""))
            home_sets = away_sets = home_points = away_points = None
            if satz_idx is not None and len(tds) > satz_idx:
                home_sets, away_sets = parse_score(_cell_text(tds[satz_idx]))
            if pkt_idx is not None and len(tds) > pkt_idx:
                home_points, away_points = parse_score(_cell_text(tds[pkt_idx]))

            def split_names(raw: str, code: str) -> List[str]:
                if walkover or not raw:
                    return []
                if code.upper().startswith("D"):
                    return [clean_space(part) for part in raw.split("/") if clean_space(part)]
                return [clean_space(raw)]

            matches.append(
                {
                    "ordinal": len(matches) + 1,
                    "match_type": "doubles" if home_code.upper().startswith("D") else "singles",
                    "home_code": home_code,
                    "away_code": away_code,
                    "home_names": split_names(home_raw, home_code),
                    "away_names": split_names(away_raw, away_code),
                    "home_sets": home_sets,
                    "away_sets": away_sets,
                    "home_points": home_points,
                    "away_points": away_points,
                    "set_scores": ", ".join(set_scores) if set_scores else None,
                    "is_walkover": walkover,
                }
            )
        if match_table_found:
            break
    if not match_table_found:
        raise ValueError("Spielbericht match table not found")
    return {"roster": roster, "matches": matches}
