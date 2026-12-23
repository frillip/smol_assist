"""What is fetched, where from, when, and how long each lasts.

Shared by the fetcher (paths, schedules, expiry) and the web service (health).
All times are Unix seconds, UTC. "Hour H" is data recorded H:00 to H:59.

The schedule and expiry constants below come from timings measured on the
archive (2026-12-20): per-station hourly files appear 0-45 min after their
hour ends; the hourly merged GPS file is rewritten each hour; the daily
merged multi-GNSS file appeared about 13:35 the next day.
"""

from __future__ import annotations

import re
import time
from calendar import timegm
from dataclasses import dataclass
from typing import Any


MINUTE = 60
HOUR = 3600
DAY = 86400

# Per-station hourly mixed navigation files (the ephemerides).
# Most stations publish 0-20 min after the hour ends; some are consistently later
# (LICC00GBR lands at +61 min every hour), so polling carries on to +120 min.
STATION_POLL_OFFSETS = tuple(m * MINUTE for m in (5, 15, 30, 45, 60, 75, 90, 120))
STATION_LOOKBACK = 150 * MINUTE     # hours that ended this recently are still polled
STATION_STALE_AFTER = 150 * MINUTE  # after the hour ends: the next hour's file is then
                                    # overdue even from a station that publishes at +61 min

# Hourly merged GPS file (GPS ephemerides from every station, GPS UTC and iono).
MERGED_POLL_OFFSETS = (15 * MINUTE, 45 * MINUTE)   # past each hour
MERGED_STALE_AFTER = 150 * MINUTE   # after its content last changed: two missed updates
MERGED_YESTERDAY_FOR = 2 * HOUR     # into a day, yesterday's file may still be the newest

# Daily merged multi-GNSS file (UTC and iono for Galileo, BeiDou, QZSS).
DAILY_FIRST_POLL = 13 * HOUR        # into the following day
DAILY_RETRY = HOUR
DAILY_STALE_AFTER = 66 * HOUR       # after the day it covers starts: the next day's file
                                    # is then hours late; its UTC sets (72 h) still hold

STATION_HOURLY = "station_hourly"
GPS_HOURLY_MERGED = "gps_hourly_merged"
MULTI_GNSS_DAILY = "multi_gnss_daily"

# TRUST: a name from a server listing becomes a local path only if it matches this.
STATION_FILE_RE = re.compile(
    r"(?P<station>[A-Z0-9]{4}[0-9]{2}[A-Z]{3})_[RSU]_"
    r"(?P<year>\d{4})(?P<doy>\d{3})(?P<hour>\d\d)00_01H_MN\.rnx\.gz"
)


@dataclass(frozen=True)
class DatasetInfo:
    title: str
    gives: str
    source: str
    doi: str


DATASETS = {
    STATION_HOURLY: DatasetInfo(
        "Hourly mixed broadcast ephemeris, per station",
        "GPS, Galileo and BeiDou ephemerides",
        "CDDIS", "10.5067/GNSS/gnss_hourly_x_001"),
    GPS_HOURLY_MERGED: DatasetInfo(
        "Hourly combined GPS broadcast ephemeris",
        "GPS ephemerides from every station, GPS UTC, ionosphere and leap seconds",
        "CDDIS", "10.5067/GNSS/gps_hourly_b_001"),
    MULTI_GNSS_DAILY: DatasetInfo(
        "Daily merged multi-GNSS broadcast ephemeris",
        "Galileo, BeiDou and QZSS UTC and ionosphere parameters, leap seconds",
        "CDDIS", "10.5067/GNSS/gnss_daily_multi_b_001"),
}


def start_of(t: int, period: int) -> int:
    return t - t % period


def _year_doy(t: int) -> tuple[int, int]:
    tm = time.gmtime(t)
    return tm.tm_year, tm.tm_yday


def station_dir(hour_start: int) -> str:
    year, doy = _year_doy(hour_start)
    return f"hourly/{year}/{doy:03d}/{time.gmtime(hour_start).tm_hour:02d}"


def station_file_hour(name: str) -> tuple[str, int] | None:
    """(station, hour start) for a valid file name, else None."""
    match = STATION_FILE_RE.fullmatch(name)
    if not match:
        return None
    year, doy, hour = int(match["year"]), int(match["doy"]), int(match["hour"])
    if not 1 <= doy <= 366 or hour > 23:
        return None
    return match["station"], timegm((year, 1, 1, 0, 0, 0)) + (doy - 1) * DAY + hour * HOUR


def merged_path(day_start: int) -> str:
    year, doy = _year_doy(day_start)
    return f"hourly/{year}/{doy:03d}/hour{doy:03d}0.{year % 100:02d}n.gz"


def daily_path(day_start: int) -> str:
    year, doy = _year_doy(day_start)
    return f"daily/{year}/brdc/BRDC00IGS_R_{year}{doy:03d}0000_01D_MN.rnx.gz"


def latest_due(now: int, bases: list[int], offsets: tuple[int, ...]) -> int | None:
    """The latest base + offset not after now."""
    due = [b + o for b in bases for o in offsets if b + o <= now]
    return max(due) if due else None


def is_due(now: int, bases: list[int], offsets: tuple[int, ...], last_poll: int | None) -> bool:
    """A poll is due when a scheduled time has passed since the last poll."""
    due = latest_due(now, bases, offsets)
    return due is not None and (last_poll is None or last_poll < due)


# --- Health, for /dataset and /ready -------------------------------------------------------

PRIVATE_FILE_KEYS = {"last_modified_http", "path"}


def public_file(record: dict[str, Any]) -> dict[str, Any]:
    """A file record without the fetcher's own bookkeeping (local path, HTTP date)."""
    return {k: v for k, v in record.items() if k not in PRIVATE_FILE_KEYS}


def _failing(ds: dict[str, Any]) -> bool:
    """The latest attempt failed (after the latest success, if any)."""
    error_time = ds.get("last_error_time")
    return error_time is not None and error_time >= (ds.get("last_success") or 0)


def _common(info: DatasetInfo, ds: dict[str, Any]) -> dict[str, Any]:
    return {
        "doi": info.doi,
        "gives": info.gives,
        "last_attempt": ds.get("last_attempt"),
        "last_error": ds.get("last_error") if _failing(ds) else None,
        "last_success": ds.get("last_success"),
        "source": info.source,
        "title": info.title,
    }


def _single_report(now: int, key: str, state: dict[str, Any]) -> dict[str, Any]:
    ds = state.get("datasets", {}).get(key, {})
    record = ds.get("file")
    if not record:
        health, expires, files = "missing", None, []
    else:
        expires = record["expires"]
        files = [public_file(record)]
        health = "stale" if now >= expires else "degraded" if _failing(ds) else "ok"
    return {**_common(DATASETS[key], ds), "expires": expires, "files": files, "health": health}


def _station_report(now: int, state: dict[str, Any]) -> dict[str, Any]:
    ds = state.get("datasets", {}).get(STATION_HOURLY, {})
    configured = ds.get("configured", [])
    min_fresh = ds.get("min_fresh", 1)
    held = {name: entry["file"] for name, entry in ds.get("stations", {}).items()
            if name in configured and entry.get("file")}
    fresh = sorted(name for name, record in held.items() if now < record["expires"])

    # The set lasts until fewer than min_fresh stations are fresh.
    ends = sorted((record["expires"] for record in held.values()), reverse=True)
    need = max(min_fresh, 1)
    expires = ends[need - 1] if len(ends) >= need else None

    if not held:
        health = "missing"
    elif len(fresh) < need:
        health = "stale"
    elif len(fresh) < len(configured) or _failing(ds):
        health = "degraded"
    else:
        health = "ok"
    files = [{**public_file(held[name]), "station": name} for name in sorted(held)]
    return {
        **_common(DATASETS[STATION_HOURLY], ds),
        "expires": expires,
        "files": files,
        "health": health,
        "stations": {"configured": list(configured), "fresh": fresh, "min_fresh": min_fresh},
    }


def report(now: int, state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        STATION_HOURLY: _station_report(now, state),
        GPS_HOURLY_MERGED: _single_report(now, GPS_HOURLY_MERGED, state),
        MULTI_GNSS_DAILY: _single_report(now, MULTI_GNSS_DAILY, state),
    }
