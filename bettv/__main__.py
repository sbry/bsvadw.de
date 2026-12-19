"""Command line entry point: python -m bettv run|scrape|export|publish|status."""
from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import List, Optional

from .config import Config
from .db import connect, init_db, utcnow
from .export import EXPORT_FILENAME, write_export
from .publish import publish_file
from .scraper import Scraper, ScrapeStats

logger = logging.getLogger("bettv")


class RunLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = self.path.open("a+")
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.fh.seek(0)
            self.fh.truncate()
            self.fh.write(f"{os.getpid()}\n")
            self.fh.flush()
            return True
        except BlockingIOError:
            self.fh.close()
            self.fh = None
            return False

    def release(self) -> None:
        if self.fh is not None:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


def _setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )


def _start_run(conn: sqlite3.Connection) -> int:
    cur = conn.execute(
        "INSERT INTO run_log (started_at, status) VALUES (?, 'running')", (utcnow(),)
    )
    conn.commit()
    return int(cur.lastrowid)


def _finish_run(
    conn: sqlite3.Connection, run_id: int, status: str, stats: Optional[dict], errors: Optional[List[str]]
) -> None:
    conn.execute(
        "UPDATE run_log SET finished_at = ?, status = ?, stats_json = ?, error_text = ? WHERE id = ?",
        (
            utcnow(), status, json.dumps(stats or {}, sort_keys=True),
            "\n".join(errors) if errors else None, run_id,
        ),
    )
    conn.commit()


def _do_scrape(config: Config, args) -> tuple:
    conn = connect(config.db_path)
    init_db(conn)
    run_id = _start_run(conn)
    scraper = Scraper(
        config,
        conn,
        only_league_ids=args.only_league if getattr(args, "only_league", None) else None,
        max_reports=args.max_reports if getattr(args, "max_reports", None) else None,
    )
    stats: ScrapeStats = ScrapeStats()
    errors: List[str] = []
    try:
        stats, errors = scraper.run()
        conn.commit()
    except Exception as exc:
        logger.exception("Scrape failed")
        errors = errors + [f"Fatal: {exc}"]
        _finish_run(conn, run_id, "failed", stats.as_dict(), errors)
        conn.close()
        raise
    return conn, run_id, stats, errors


def cmd_run(config: Config, args) -> int:
    config.ensure_dirs()
    lock = RunLock(config.data_dir / "bettv.lock")
    if not lock.acquire():
        logger.error("Another BETTV run is already active; exiting")
        return 75
    conn = None
    run_id = None
    stats = ScrapeStats()
    errors: List[str] = []
    status = "failed"
    try:
        conn, run_id, stats, errors = _do_scrape(config, args)
        export_path = write_export(conn, config.club_id, config.public_dir, config.lpz_base)
        if not args.no_upload:
            publish_file(config, export_path)
        status = "partial" if errors else "ok"
    except Exception as exc:
        logger.exception("Run failed")
        if not errors:
            errors = [str(exc)]
        status = "failed"
    finally:
        if conn is not None and run_id is not None:
            _finish_run(conn, run_id, status, stats.as_dict(), errors)
            conn.close()
        lock.release()
    logger.info("Run status=%s stats=%s errors=%d", status, json.dumps(stats.as_dict(), sort_keys=True), len(errors))
    if errors:
        logger.error("Errors:\n%s", "\n".join(errors))
    return 0 if status == "ok" else 1


def cmd_scrape(config: Config, args) -> int:
    config.ensure_dirs()
    lock = RunLock(config.data_dir / "bettv.lock")
    if not lock.acquire():
        logger.error("Another BETTV run is already active; exiting")
        return 75
    conn = None
    run_id = None
    stats = ScrapeStats()
    errors: List[str] = []
    status = "failed"
    try:
        conn, run_id, stats, errors = _do_scrape(config, args)
        status = "partial" if errors else "ok"
    except Exception as exc:
        logger.exception("Scrape failed")
        if not errors:
            errors = [str(exc)]
    finally:
        if conn is not None and run_id is not None:
            _finish_run(conn, run_id, status, stats.as_dict(), errors)
            conn.close()
        lock.release()
    logger.info("Scrape status=%s stats=%s errors=%d", status, json.dumps(stats.as_dict(), sort_keys=True), len(errors))
    if errors:
        logger.error("Errors:\n%s", "\n".join(errors))
    return 0 if status == "ok" else 1


def cmd_export(config: Config, args) -> int:
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    try:
        write_export(conn, config.club_id, config.public_dir, config.lpz_base)
    finally:
        conn.close()
    return 0


def cmd_publish(config: Config, args) -> int:
    export_path = config.public_dir / EXPORT_FILENAME
    publish_file(config, export_path)
    return 0


def cmd_status(config: Config, args) -> int:
    conn = connect(config.db_path)
    init_db(conn)
    result = {"db": str(config.db_path), "export": str(config.public_dir / EXPORT_FILENAME)}
    for table in ("teams", "players", "team_games", "matches", "lpz_history", "run_log"):
        result[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    last = conn.execute("SELECT * FROM run_log ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        result["last_run"] = {key: last[key] for key in last.keys()}
    conn.close()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m bettv", description="Incremental BETTV scraper for bsvadw.de")
    parser.add_argument("-v", "--verbose", action="store_true", help="enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_scrape_options(p):
        p.add_argument("--only-league", type=int, action="append", help="only process this L2P league ID (repeatable, for debugging)")
        p.add_argument("--max-reports", type=int, default=0, help="maximum match reports to fetch in this run (0 = unlimited)")

    p_run = sub.add_parser("run", help="scrape, export JSON, and upload it")
    add_scrape_options(p_run)
    p_run.add_argument("--no-upload", action="store_true", help="scrape and export, but skip FTPS upload")
    p_run.set_defaults(func=cmd_run)

    p_scrape = sub.add_parser("scrape", help="scrape into SQLite only")
    add_scrape_options(p_scrape)
    p_scrape.set_defaults(func=cmd_scrape)

    p_export = sub.add_parser("export", help="regenerate the static JSON export from SQLite")
    p_export.set_defaults(func=cmd_export)

    p_publish = sub.add_parser("publish", help="upload the existing JSON export over FTPS")
    p_publish.set_defaults(func=cmd_publish)

    p_status = sub.add_parser("status", help="show database and export counters")
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    config = Config.from_env()
    try:
        return int(args.func(config, args))
    except KeyboardInterrupt:
        logger.error("Interrupted")
        return 130
    except Exception:
        logger.exception("Command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
