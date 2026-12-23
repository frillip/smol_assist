"""Fetching /assist and the checks every client makes on the answer (API: client obligations)."""

from __future__ import annotations

import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from . import CLIENT_VERSION

API_PATH = "/smol_assist/api/v1/assist"
MAX_CLOCK_DIFFERENCE = 600      # discard a response whose `generated` is further than this from our UTC
MIN_REMAINING = 600             # write only items valid for at least this much longer


class FetchError(RuntimeError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after      # the service's Retry-After, s (429, 503)


def is_loopback(host: str | None) -> bool:
    """This host only: 127.0.0.0/8, ::1, or the name localhost."""
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_server(server: str, plain_http: bool = False) -> str:
    """The service's base URL, checked: https://, or http:// to this host when plain_http
    is allowed. Nothing else: the answer decides what is written to the receiver."""
    parts = urllib.parse.urlsplit(server.strip())
    if parts.username or parts.password or parts.query or parts.fragment or not parts.hostname:
        raise FetchError(f"not a service URL: {server!r} (like https://assist.example.org)")
    # TRUST: plain http only where nobody else can be on the path.
    if parts.scheme == "http":
        if not plain_http:
            raise FetchError(f"{server}: plain http needs plain_http = true, and only to this host")
        if not is_loopback(parts.hostname):
            raise FetchError(f"{server}: plain http only to this host (127.0.0.0/8, [::1] or localhost)")
    elif parts.scheme != "https":
        raise FetchError(f"{server}: the service must be https:// (or http:// to this host)")
    return server.strip().rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The service never redirects; following one could leave https or this host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise FetchError(f"the service redirected (HTTP {code} to {newurl}): not followed")


_OPENER = urllib.request.build_opener(_NoRedirect)


@dataclass
class Request:
    server: str
    gnss: tuple[str, ...] = ()               # empty: all
    lat: float | None = None
    lon: float | None = None
    prec: int | None = None
    content: tuple[str, ...] = ("fields",)
    timeout: float = 30.0
    plain_http: bool = False                 # http:// allowed, to this host only

    def url(self) -> str:
        query: dict[str, str] = {"content": ",".join(self.content)}
        if self.gnss:
            query["gnss"] = ",".join(self.gnss)
        if self.lat is not None and self.lon is not None:
            # Rounded here, not only on the server: the precise position stays on this host.
            if self.prec is None:
                raise ValueError("a position for the service needs its precision (decimals)")
            prec = self.prec
            query["lat"], query["lon"] = f"{round(self.lat, prec):.{prec}f}", f"{round(self.lon, prec):.{prec}f}"
            query["prec"] = str(prec)
        return check_server(self.server, self.plain_http) + API_PATH + "?" + urllib.parse.urlencode(query)


def fetch(req: Request) -> dict[str, Any]:
    request = urllib.request.Request(req.url(), headers={
        "User-Agent": f"smol-assist-client/{CLIENT_VERSION}", "Accept": "application/json"})
    try:
        with _OPENER.open(request, timeout=req.timeout) as response:
            body = response.read(4 << 20)
    except urllib.error.HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", "replace")
        try:
            detail = json.loads(detail)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            pass
        retry_after = None
        try:
            retry_after = float(exc.headers.get("Retry-After", ""))
        except (TypeError, ValueError, AttributeError):
            pass
        raise FetchError(f"HTTP {exc.code}: {detail}", retry_after) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise FetchError(str(exc)) from exc
    try:
        return json.loads(body)
    except ValueError as exc:
        raise FetchError("the answer is not JSON") from exc


def check_generated(response: dict[str, Any], now: float) -> None:
    generated = response.get("generated")
    if not isinstance(generated, int):
        raise FetchError("no `generated` in the answer")
    if abs(generated - now) > MAX_CLOCK_DIFFERENCE:
        raise FetchError(f"`generated` is {generated - now:+.0f} s from our clock: a stale answer, "
                         "or our clock is wrong; not used")


@dataclass
class Item:
    """One record or parameter set from the answer."""
    gnss: str
    kind: str                     # ephemeris, utc, iono, time_offset
    sv: int | None
    valid_from: int
    valid_until: int
    fields: dict[str, Any]        # the broadcast integers (content=fields)
    ubx: str | None = None        # the server's frame, base64 (content=ubx)


def items(response: dict[str, Any]) -> list[Item]:
    out = []
    for gnss, block in sorted(response.get("gnss", {}).items()):
        for record in block.get("ephemeris", []):
            out.append(Item(gnss, "ephemeris", record["sv"], record["valid_from"], record["valid_until"],
                            {k: v for k, v in record.items() if k not in _META}, record.get("ubx")))
        for kind in ("utc", "time_offset", "iono"):
            if kind in block:
                p = block[kind]
                out.append(Item(gnss, kind, None, p["valid_from"], p["valid_until"],
                                {k: v for k, v in p.items() if k not in _META}, p.get("ubx")))
    return out


_META = {"valid_from", "valid_until", "ubx", "confirmed", "received", "source"}


def usable(item: Item, now: float, remaining: float = MIN_REMAINING) -> bool:
    return item.valid_from <= now and item.valid_until >= now + remaining
