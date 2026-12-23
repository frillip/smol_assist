"""HTTPS access to the CDDIS archive with an Earthdata Login user token.

CDDIS accepts the token as ``Authorization: Bearer <token>`` (checked against
the archive 2026-12-20). The token is only ever sent to the archive's own host:
redirects are followed by hand, and one that leaves the host is refused. A
redirect to Earthdata Login, a 401/403, or an HTML page where a file was
expected all mean the token was not accepted, and raise ``AuthError``, which
stops the run: retrying the other files would only repeat the refusal.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests


URS_HOST = "urs.earthdata.nasa.gov"
REDIRECT_CODES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 3
CHUNK_BYTES = 64 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024   # the daily merged file is ~1.5 MB compressed
MAX_LIST_BYTES = 2 * 1024 * 1024    # a directory listing
GZIP_MAGIC = b"\x1f\x8b"


class FetchError(Exception):
    """The archive could not be read (network, HTTP status, size, content)."""


class AuthError(FetchError):
    """The archive refused the token."""


@dataclass(frozen=True)
class Download:
    """Result of a GET. ``path`` is a temporary file the caller moves or deletes."""

    status: str                  # "ok", "not_modified" or "not_found"
    path: Path | None = None
    sha256: str | None = None
    size: int = 0
    last_modified: int | None = None       # Unix seconds, from the server
    last_modified_http: str | None = None  # as sent, for If-Modified-Since


def token_expiry(token: str) -> int | None:
    """The ``exp`` claim of an Earthdata token (a JWT), or None.

    TRUST: read without verifying the signature, so only good for a warning
    before the token runs out, never for deciding access.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError):
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    return exp if isinstance(exp, int) else None


def _http_time(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError):
        return None


def parse_listing(text: str) -> list[str]:
    """File names from a CDDIS ``?list`` response: ``name size`` per line.

    Summary lines start with '#'. Names are returned as given; callers match
    them against the pattern they expect before using one in a path.
    """
    names = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        names.append(line.split()[0])
    return names


class CddisClient:
    def __init__(self, base_url: str, token: str, user_agent: str, timeout_s: float,
                 session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.host = urlsplit(self.base_url).hostname
        self.token = token
        self.timeout_s = timeout_s
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = user_agent

    def url(self, rel: str) -> str:
        return f"{self.base_url}/{rel.lstrip('/')}"

    def _get(self, rel: str, headers: dict[str, str] | None = None) -> requests.Response:
        url = self.url(rel)
        for _ in range(MAX_REDIRECTS + 1):
            # TRUST: Authorization is set per request, never on the session, so
            # nothing but this loop decides where the token goes.
            request_headers = {"Authorization": f"Bearer {self.token}", **(headers or {})}
            try:
                response = self.session.get(url, headers=request_headers, stream=True,
                                            timeout=self.timeout_s, allow_redirects=False)
            except requests.RequestException as exc:
                raise FetchError(f"{url}: {exc}") from exc

            if response.status_code in REDIRECT_CODES:
                target = urljoin(url, response.headers.get("Location", ""))
                response.close()
                parts = urlsplit(target)
                if parts.hostname == URS_HOST:
                    raise AuthError("redirected to Earthdata Login: token missing, expired or refused")
                if parts.scheme != "https" or parts.hostname != self.host:
                    raise FetchError(f"{url}: redirect to {parts.hostname} refused")
                url = target
                continue
            if response.status_code in (401, 403):
                response.close()
                raise AuthError(f"{url}: HTTP {response.status_code}, token refused")
            return response
        raise FetchError(f"{self.url(rel)}: too many redirects")

    def list_dir(self, rel_dir: str, pattern: str) -> list[str] | None:
        """Names in an archive directory matching a glob, or None if it does not exist."""
        response = self._get(f"{rel_dir.rstrip('/')}/{pattern}?list")
        with response:
            if response.status_code == 404:
                return None
            if response.status_code != 200:
                raise FetchError(f"{response.url}: HTTP {response.status_code}")
            body = b""
            for chunk in response.iter_content(CHUNK_BYTES):
                body += chunk
                if len(body) > MAX_LIST_BYTES:
                    raise FetchError(f"{response.url}: listing larger than {MAX_LIST_BYTES} bytes")
        if body.lstrip()[:1] == b"<":
            raise AuthError("got an HTML page for a listing (usually the Earthdata Login page)")
        return parse_listing(body.decode("utf-8", errors="replace"))

    def download(self, rel_path: str, dest_dir: Path, if_modified_since: str | None = None) -> Download:
        """GET a gzip file into a temporary file in dest_dir (same filesystem as its target)."""
        headers = {"If-Modified-Since": if_modified_since} if if_modified_since else None
        response = self._get(rel_path, headers)
        with response:
            if response.status_code == 404:
                return Download("not_found")
            if response.status_code == 304:
                return Download("not_modified")
            if response.status_code != 200:
                raise FetchError(f"{response.url}: HTTP {response.status_code}")

            dest_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".part-", dir=dest_dir)
            tmp = Path(tmp_name)
            digest = hashlib.sha256()
            size = 0
            head = b""
            try:
                with os.fdopen(fd, "wb") as out:
                    for chunk in response.iter_content(CHUNK_BYTES):
                        size += len(chunk)
                        if size > MAX_FILE_BYTES:
                            raise FetchError(f"{response.url}: larger than {MAX_FILE_BYTES} bytes")
                        if len(head) < 2:
                            head += chunk[:2]
                        digest.update(chunk)
                        out.write(chunk)
                if head[:1] == b"<":
                    raise AuthError("got an HTML page instead of a file (usually the Earthdata Login page)")
                if head[:2] != GZIP_MAGIC:
                    raise FetchError(f"{response.url}: not a gzip file")
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise

        last_modified_http = response.headers.get("Last-Modified")
        return Download("ok", tmp, digest.hexdigest(), size,
                        _http_time(last_modified_http), last_modified_http)

