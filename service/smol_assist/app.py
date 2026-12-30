#!/usr/bin/env python3
"""SmolAssist web service.

    GET /smol/assist/api/v1/assist    ephemerides and parameters for a client (API.md)
    GET /smol/assist/api/v1/health    the process answers
    GET /smol/assist/api/v1/ready     the components and data are usable
    GET /smol/assist/api/v1/dataset   files, store, sources, agreement, health

The service reads two files the other services write: the fetcher's
state.json and the ingest service's store.json. It holds no credentials and
makes no outgoing requests. Run it as ONE Gunicorn worker (with threads):
the per-address rate limit and the response cache live in this process.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, request
from werkzeug.exceptions import HTTPException

from . import SOFTWARE_VERSION
from .assist import MARGIN, RequestError, build, parse_query
from .config import DEFAULT_DATA_DIR
from .datasets import DAY, GPS_HOURLY_MERGED, STATION_HOURLY, report
from .state import StateReader
from .store import STORE_FILE, Store

logger = logging.getLogger("smol_assist.app")

API_PREFIX = "/smol/assist/api/v1"  # the old /smol_assist/api/v1/: the front end maps it here
PROTOCOL_VERSION = 1

FETCHER_STALE_AFTER = 15 * 60   # three missed timer runs
STORE_STALE_AFTER = 180         # the ingest service writes at least every minute
TOKEN_WARN_BEFORE = 14 * DAY
USABLE = {"ok", "degraded"}

RATE_PER_HOUR = 12              # per address (IPv6: per /64)
RATE_BURST = 4
RATE_ADDRESSES = 10000          # remembered at once, about 2 MB of them; a home server sees a few
CACHE_SECONDS = 60


class StoreReader:
    """The ingest service's snapshot, re-read only when the file changes."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / STORE_FILE
        self._signature: tuple | None = None
        self._value: tuple[Store, dict[str, Any]] | None = None
        self._lock = threading.Lock()

    def get(self) -> tuple[Store, dict[str, Any]] | None:
        with self._lock:
            try:
                st = self.path.stat()
                signature = (st.st_ino, st.st_mtime_ns, st.st_size)
                if signature != self._signature:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    self._value = (Store.from_json(raw), {k: raw.get(k) for k in ("generated", "status")})
                    self._signature = signature
            except (OSError, ValueError, KeyError) as exc:
                if self._value is not None:
                    logger.warning("store snapshot unreadable: %s", exc)
                self._value, self._signature = None, None
            return self._value


class RateLimiter:
    """Token bucket per address: RATE_BURST at once, refilled at RATE_PER_HOUR.

    Kept in the order last used, so the work and the memory a request can cost
    are bounded, whoever asks: the ones to forget are at the front.
    """

    def __init__(self, per_hour: float = RATE_PER_HOUR, burst: int = RATE_BURST,
                 max_addresses: int = RATE_ADDRESSES):
        self.rate = per_hour / 3600.0
        self.burst = burst
        self.max_addresses = max_addresses
        self.buckets: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    @staticmethod
    def key(address: str) -> str:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return address
        if ip.version == 6:
            if ip.ipv4_mapped is not None:
                return str(ip.ipv4_mapped)
            return str(ipaddress.ip_network(f"{ip}/64", strict=False))
        return str(ip)

    def take(self, address: str, now: float) -> float:
        """0 if allowed, else seconds until the next request would be. now: a monotonic clock."""
        key = self.key(address)
        with self.lock:
            # Out and in again: to the end of the order.
            tokens, last = self.buckets.pop(key, (float(self.burst), now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            allowed = tokens >= 1
            self.buckets[key] = (tokens - 1 if allowed else tokens, now)
            self._forget(now)
            return 0.0 if allowed else (1 - tokens) / self.rate

    def _forget(self, now: float) -> None:
        """Drop the addresses idle longest: two at most, as a request adds one at most.

        One whose bucket has filled again is as good as new, and nothing is
        lost. Past max_addresses one goes earlier, and that address has a fresh
        burst: better than turning every new address away, and whoever has
        10,000 to ask from gains nothing by it.
        """
        full = self.burst / self.rate
        for _ in range(2):
            key, (_, last) = next(iter(self.buckets.items()))
            if now - last <= full and len(self.buckets) <= self.max_addresses:
                return
            del self.buckets[key]


def client_address(trust_proxy: bool) -> str:
    """As tzinfo v1: the last X-Forwarded-For address is the one the proxy added."""
    remote = request.remote_addr or ""
    if not trust_proxy:
        return remote
    candidate = request.headers.get("X-Forwarded-For", "").rsplit(",", 1)[-1].strip()
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return remote
    return candidate


def ready_checks(now: int, state: dict | None, store_value) -> dict[str, bool]:
    fetcher = (state or {}).get("fetcher", {})
    datasets = report(now, state or {})
    token_expires = fetcher.get("token_expires")
    last_run = fetcher.get("last_run")
    store, extra = store_value if store_value else (None, {})
    generated = (extra or {}).get("generated")
    ntrip = ((extra or {}).get("status") or {}).get("ntrip") or {}
    servable = store.summary(now, MARGIN) if store else {}
    return {
        # Gating: the store is being kept, and has something to serve.
        "store": generated is not None and now - generated < STORE_STALE_AFTER,
        "ephemerides": any(s["servable"] >= 4 for s in servable.values()),
        # Reported only.
        "fetcher": last_run is not None and now - last_run < FETCHER_STALE_AFTER,
        "ntrip": any(m.get("connected") for m in ntrip.values()),
        "rinex_files": datasets[STATION_HOURLY]["health"] in USABLE
                       or datasets[GPS_HOURLY_MERGED]["health"] in USABLE,
        "utc_parameters": bool(store and store.param("gps", "utc", now, MARGIN)),
        "auth": state is not None and not fetcher.get("auth_error")
                and (token_expires is None or token_expires - now > TOKEN_WARN_BEFORE),
    }


GATING = ("store", "ephemerides")


def create_app(data_dir: str | None = None) -> Flask:
    """Application factory used by Gunicorn and tests."""
    root = Path(data_dir or os.getenv("SMOL_ASSIST_DATA_DIR", DEFAULT_DATA_DIR))
    state_reader = StateReader(root)
    store_reader = StoreReader(root)
    limiter = RateLimiter()
    trust_proxy = os.getenv("SMOL_ASSIST_TRUST_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}
    cache: dict[tuple, tuple[float, bytes, int, str]] = {}
    cache_lock = threading.Lock()

    app = Flask(__name__)
    app.json.sort_keys = True     # keep protocol keys alphabetical, as tzinfo does

    def error(status: int, code: str, message: str, headers: dict | None = None):
        response = jsonify({"error": {"code": code, "message": message}})
        response.status_code = status
        for k, v in (headers or {}).items():
            response.headers[k] = v
        return response

    @app.errorhandler(404)
    def handle_404(_exc):
        return error(404, "not_found", "Endpoint not found")

    @app.errorhandler(Exception)
    def handle_unexpected_error(exc: Exception):
        if isinstance(exc, HTTPException):
            return error(exc.code, (exc.name or "error").lower().replace(" ", "_"), exc.description)
        app.logger.exception("Unhandled request error: %s", exc)
        return error(500, "internal_error", "Internal server error")

    @app.get(f"{API_PREFIX}/health")
    def health_endpoint():
        return jsonify({"status": "ok"})

    @app.get(f"{API_PREFIX}/ready")
    def ready_endpoint():
        checks = ready_checks(int(time.time()), state_reader.get(), store_reader.get())
        ready = all(checks[name] for name in GATING)
        return jsonify({"status": "ready" if ready else "not_ready", **checks}), 200 if ready else 503

    @app.get(f"{API_PREFIX}/assist")
    def assist_endpoint():
        now = time.time()
        # Not by now: the host's clock set back would leave every address in debt.
        wait = limiter.take(client_address(trust_proxy), time.monotonic())
        if wait:
            seconds = math.ceil(wait)
            return error(429, "rate_limited", f"Too many requests: try again in {seconds} s",
                         {"Retry-After": str(seconds)})
        try:
            q = parse_query(request.args)
        except RequestError as exc:
            return error(exc.status, exc.code, exc.message)
        value = store_reader.get()
        if value is None:
            return error(503, "not_ready", "No store yet: the ingest service has not written one")
        store, meta = value
        # Keyed by the snapshot too: a new snapshot (a dispute withdrawing a record,
        # say) is served at once, not after the cache entry runs out.
        key = (q.cache_key(), meta.get("generated"))
        with cache_lock:
            hit = cache.get(key)
            if hit and now - hit[0] < CACHE_SECONDS:
                return Response(hit[1], status=hit[2], mimetype=hit[3])
        try:
            # Built with the cache's lifetime added to the margin, so a cached copy
            # still gives every record its 15 minutes when delivered.
            body, status = build(store, q, int(now), cache_s=CACHE_SECONDS), 200
            if q.fmt == "ubx":                  # raw frames, for one-shot tools (cat > /dev/ttyX)
                payload, mimetype = body["ubx"], "application/octet-stream"
            else:
                payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
                mimetype = "application/json"
        except RequestError as exc:
            return error(exc.status, exc.code, exc.message)
        with cache_lock:
            if len(cache) > 1000:
                cache.clear()
            cache[key] = (now, payload, status, mimetype)
        return Response(payload, status=status, mimetype=mimetype)

    @app.get(f"{API_PREFIX}/dataset")
    def dataset_endpoint():
        now = int(time.time())
        state = state_reader.get()
        value = store_reader.get()
        if state is None and value is None:
            return error(503, "no_data", "No dataset state yet: the fetcher and ingest services have not run")
        fetcher = (state or {}).get("fetcher", {})
        body: dict[str, Any] = {
            "datasets": report(now, state or {}),
            "fetcher": {"last_run": fetcher.get("last_run"), "last_run_ok": fetcher.get("last_run_ok"),
                        "software": fetcher.get("software")},
            "generated": now,
            "software": SOFTWARE_VERSION,
            "version": PROTOCOL_VERSION,
        }
        if value is not None:
            store, extra = value
            status = extra.get("status") or {}
            body["store"] = {
                "agreement": store.agreement,
                "events": store.events[-10:],
                "generated": extra.get("generated"),
                "gnss": store.summary(now, MARGIN),
                "leap_seconds": store.leap,
                "ntrip": status.get("ntrip", {}),
                "rinex": status.get("rinex", {}),
                "software": (status.get("ingest") or {}).get("software"),
            }
        return jsonify(body)

    return app
