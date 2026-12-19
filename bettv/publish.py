"""Upload the export to the static site over FTPS."""
from __future__ import annotations

import ftplib
import logging
import urllib.parse
from pathlib import Path
from typing import Optional

from .config import Config

logger = logging.getLogger(__name__)


class FTPSPublisher:
    """Small FTPS client using explicit TLS and protected data connections."""

    def __init__(self, ftps_url: str, timeout: float = 60.0) -> None:
        parsed = urllib.parse.urlparse(ftps_url)
        if parsed.scheme != "ftps" or not parsed.hostname or not parsed.username:
            raise ValueError("FTPS_URL must look like ftps://user:password@host:port")
        self.host = parsed.hostname
        self.port = parsed.port or 21
        self.username = urllib.parse.unquote(parsed.username)
        self.password = urllib.parse.unquote(parsed.password or "")
        self.timeout = timeout
        self.ftp: Optional[ftplib.FTP_TLS] = None

    def __enter__(self) -> "FTPSPublisher":
        self.connect()
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def connect(self) -> None:
        ftp = _SessionReusingFTP_TLS(timeout=self.timeout)
        ftp.connect(self.host, port=self.port)
        ftp.login(self.username, self.password)
        ftp.prot_p()
        ftp.set_pasv(True)
        self.ftp = ftp

    def close(self) -> None:
        if self.ftp is not None:
            try:
                self.ftp.quit()
            except Exception:
                try:
                    self.ftp.close()
                except Exception:
                    pass
            self.ftp = None

    def _ensure_dir(self, remote_dir: str) -> None:
        assert self.ftp is not None
        ftp = self.ftp
        try:
            ftp.cwd("/")
        except ftplib.error_perm:
            pass
        for part in [p for p in remote_dir.strip("/").split("/") if p]:
            try:
                ftp.cwd(part)
            except ftplib.error_perm:
                ftp.mkd(part)
                try:
                    ftp.sendcmd(f"SITE CHMOD 755 {part}")
                except ftplib.error_perm:
                    pass
                ftp.cwd(part)

    def upload(self, local_path: Path, remote_dir: str, remote_name: Optional[str] = None) -> str:
        assert self.ftp is not None
        ftp = self.ftp
        remote_name = remote_name or local_path.name
        self._ensure_dir(remote_dir)
        tmp_name = f".{remote_name}.uploading"
        try:
            ftp.delete(tmp_name)
        except ftplib.error_perm:
            pass
        with local_path.open("rb") as fh:
            ftp.storbinary(f"STOR {tmp_name}", fh)
        try:
            # Prefer an atomic rename. Some FTP servers refuse to overwrite, so fall back.
            try:
                ftp.rename(tmp_name, remote_name)
            except ftplib.error_perm:
                try:
                    ftp.delete(remote_name)
                except ftplib.error_perm:
                    pass
                ftp.rename(tmp_name, remote_name)
        except ftplib.error_perm:
            # Last resort: store directly (briefly non-atomic, but keeps publishing possible).
            try:
                ftp.delete(tmp_name)
            except ftplib.error_perm:
                pass
            with local_path.open("rb") as fh:
                ftp.storbinary(f"STOR {remote_name}", fh)
        try:
            ftp.sendcmd(f"SITE CHMOD 644 {remote_name}")
        except ftplib.error_perm:
            pass
        return remote_dir.rstrip("/") + "/" + remote_name


class _SessionReusingFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS with TLS session reuse, required by some FTPS servers."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host,
                session=self.sock.session,
            )
        return conn, size


def publish_file(config: Config, local_path: Path) -> str:
    if not config.ftps_url:
        raise RuntimeError("FTPS_URL is not set; cannot upload to the web server")
    if not local_path.is_file():
        raise FileNotFoundError(f"Nothing to upload: {local_path}")
    with FTPSPublisher(config.ftps_url, timeout=config.http_timeout) as publisher:
        remote_path = publisher.upload(local_path, config.remote_dir)
    logger.info("Uploaded %s to %s", local_path, remote_path)
    return remote_path
