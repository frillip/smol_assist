"""Shared test helpers: fixture files and a fake archive client."""

from __future__ import annotations

import gzip
import hashlib
import os
import tempfile
from calendar import timegm
from pathlib import Path

from smol_assist.cddis import AuthError, Download
from smol_assist.config import Config

FIXTURES = Path(__file__).parent / "fixtures"
STATION_FIXTURE = FIXTURES / "APO100USA_R_20263542100_01H_MN.rnx"
GPS_FIXTURE = FIXTURES / "hour3540.26n"

# Day 354 of 2026 (2026-12-20), 00:00 UTC.
DAY354 = timegm((2026, 12, 20, 0, 0, 0))


def gz(path: Path) -> bytes:
    return gzip.compress(path.read_bytes(), mtime=0)


def make_config(data_dir: Path, stations=("APO100USA",), min_fresh=1) -> Config:
    return Config(data_dir=data_dir, keep_days=3, token="t", base_url="https://archive.test/data",
                  user_agent="test", timeout_s=5.0, stations=tuple(stations), min_fresh=min_fresh)


class FakeClient:
    """Serves files from a dict of archive path -> bytes; records every request."""

    def __init__(self, files: dict[str, bytes] | None = None):
        self.files = dict(files or {})
        self.requests: list[tuple[str, str]] = []
        self.auth_fail = False

    def url(self, rel: str) -> str:
        return f"https://archive.test/data/{rel}"

    def list_dir(self, rel_dir: str, pattern: str):
        self.requests.append(("list", rel_dir))
        if self.auth_fail:
            raise AuthError("refused")
        suffix = pattern.lstrip("*")
        names = [p.rsplit("/", 1)[1] for p in self.files
                 if p.rsplit("/", 1)[0] == rel_dir and p.endswith(suffix)]
        return names or None

    def download(self, rel: str, dest_dir: Path, if_modified_since=None) -> Download:
        self.requests.append(("get", rel))
        if self.auth_fail:
            raise AuthError("refused")
        if rel not in self.files:
            return Download("not_found")
        body = self.files[rel]
        dest_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".part-", dir=dest_dir)
        with os.fdopen(fd, "wb") as out:
            out.write(body)
        return Download("ok", Path(name), hashlib.sha256(body).hexdigest(), len(body),
                        DAY354, "Sun, 20 Dec 2026 00:00:00 GMT")
