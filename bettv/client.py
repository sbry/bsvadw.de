"""Polite, retrying HTTP client for TischtennisLive."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

import httpx

logger = logging.getLogger(__name__)


class FetchError(RuntimeError):
    pass


@dataclass
class Response:
    url: str
    status_code: int
    content: bytes
    content_type: str

    @property
    def text(self) -> str:
        encoding = "utf-8"
        if "charset=" in self.content_type.lower():
            encoding = self.content_type.lower().split("charset=", 1)[1].split(";", 1)[0].strip()
        try:
            return self.content.decode(encoding, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")


class BetTVClient:
    def __init__(
        self,
        base_url: str,
        user_agent: str,
        timeout: float = 60.0,
        retries: int = 3,
        delay: float = 0.3,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.retries = max(1, retries)
        self.delay = max(0.0, delay)
        self._last_request = 0.0
        self.request_count = 0
        self._client = httpx.Client(
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "de-DE,de;q=0.9,en;q=0.5",
            },
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "BetTVClient":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def absolute(self, url: str) -> str:
        if url.startswith("http://") or url.startswith("https://"):
            return url
        if not url.startswith("/"):
            url = "/" + url
        return self.base_url + url

    def _throttle(self) -> None:
        wait = self.delay - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def get(self, url: str) -> Response:
        url = self.absolute(url)
        last_error: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            self._throttle()
            try:
                resp = self._client.get(url)
                self.request_count += 1
                if resp.status_code >= 500 or resp.status_code == 429:
                    raise FetchError(f"HTTP {resp.status_code} for {url}")
                if resp.status_code >= 400:
                    raise FetchError(f"HTTP {resp.status_code} for {url}")
                return Response(
                    url=str(resp.url),
                    status_code=resp.status_code,
                    content=resp.content,
                    content_type=resp.headers.get("content-type", ""),
                )
            except (httpx.HTTPError, FetchError) as exc:
                last_error = exc
                if attempt < self.retries:
                    backoff = min(20.0, 1.5 * (2 ** (attempt - 1)))
                    logger.warning(
                        "Request failed (%s/%s) for %s: %s; retrying in %.1fs",
                        attempt, self.retries, url, exc, backoff,
                    )
                    time.sleep(backoff)
        raise FetchError(f"Request failed after {self.retries} attempts: {url}: {last_error}")


def is_not_available_text(text: str) -> bool:
    lowered = text.strip().lower()
    return (
        len(lowered) < 400
        and ("statistik steht noch nicht" in lowered or "keine daten" in lowered)
    )
