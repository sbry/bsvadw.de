"""Runtime configuration, loaded from the environment and repository .env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent

# Support both a checkout of bsvadw.de and a standalone deployment of bettv/.
load_dotenv(REPO_ROOT / ".env")
load_dotenv()


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return int(value)


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return float(value)


@dataclass(frozen=True)
class Config:
    base_url: str
    club_id: int
    sportart: int
    data_dir: Path
    db_path: Path
    public_dir: Path
    remote_dir: str
    recheck_days: int
    idle_refresh_days: int
    lpz_base: int
    round_retry_days: int
    http_timeout: float
    http_retries: int
    http_delay: float
    user_agent: str
    ftps_url: str | None

    @classmethod
    def from_env(cls) -> "Config":
        data_dir = Path(
            os.getenv("BETTV_DATA_DIR", str(REPO_ROOT / "bettv-data"))
        ).expanduser()
        db_path = Path(
            os.getenv("BETTV_DB_PATH", str(data_dir / "bettv.sqlite3"))
        ).expanduser()
        public_dir = Path(
            os.getenv("BETTV_PUBLIC_DIR", str(data_dir / "public"))
        ).expanduser()
        return cls(
            base_url=os.getenv("BETTV_BASE_URL", "https://bettv.tischtennislive.de").rstrip("/"),
            club_id=_env_int("BETTV_CLUB_ID", 1198),
            sportart=_env_int("BETTV_SPORTART", 96),
            data_dir=data_dir,
            db_path=db_path,
            public_dir=public_dir,
            remote_dir=os.getenv("BETTV_REMOTE_DIR", "/html/bettv-data"),
            recheck_days=_env_int("BETTV_RECHECK_DAYS", 0),
            idle_refresh_days=_env_int("BETTV_IDLE_REFRESH_DAYS", 0),
            lpz_base=_env_int("BETTV_LPZ_BASE", 16),
            round_retry_days=_env_int("BETTV_ROUND_RETRY_DAYS", 7),
            http_timeout=_env_float("BETTV_HTTP_TIMEOUT", 60.0),
            http_retries=_env_int("BETTV_HTTP_RETRIES", 3),
            http_delay=_env_float("BETTV_HTTP_DELAY", 0.3),
            user_agent=os.getenv(
                "BETTV_USER_AGENT",
                "BSVAdW-BETTV-Scraper/1.0 (+https://www.bsvadw.de; table-tennis results)",
            ),
            ftps_url=os.getenv("FTPS_URL") or None,
        )

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.public_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
