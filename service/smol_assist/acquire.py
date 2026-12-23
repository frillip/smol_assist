#!/usr/bin/env python3
"""Data acquisition: one pass per run, started by a systemd timer every 5 minutes.

    python -m smol_assist.acquire [--config PATH] run
    python -m smol_assist.acquire [--config PATH] check
    python -m smol_assist.acquire [--config PATH] stations [YYYY-DDD-HH]

``run`` reads the state file, works out what is due (schedules in datasets.py),
fetches it, checks it, moves it into place and writes the state file back. A
run with nothing due makes no requests. ``check`` tests the configuration and
the token. ``stations`` lists the stations that delivered an hourly mixed
navigation file for an hour, to choose the configured set from.

Files are kept under <data_dir>/raw/ at their archive paths, so a file's
local path is its archive path. The state records the newest file of each
dataset (of each station, for the hourly files); older ones stay on disk for
keep_days and are then removed.
"""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import sys
import time
from calendar import timegm
from pathlib import Path
from typing import Any, Callable

from . import SOFTWARE_VERSION
from .cddis import AuthError, CddisClient, Download, FetchError, token_expiry
from .config import DEFAULT_CONFIG_PATH, Config, ConfigError, load_config
from .datasets import (
    DAILY_FIRST_POLL, DAILY_RETRY, DAILY_STALE_AFTER, DAY, GPS_HOURLY_MERGED, HOUR,
    MERGED_POLL_OFFSETS, MERGED_STALE_AFTER, MERGED_YESTERDAY_FOR, MULTI_GNSS_DAILY,
    STATION_HOURLY, STATION_LOOKBACK, STATION_POLL_OFFSETS, STATION_STALE_AFTER,
    daily_path, is_due, merged_path, start_of, station_dir, station_file_hour,
)
from .rinex import RinexError, read_gzip_text, summarise
from .state import empty_state, read_state, write_state


TOKEN_WARN_BEFORE = 14 * DAY
POLL_HISTORY = 2 * DAY        # schedule bookkeeping older than this is dropped
PART_MAX_AGE = HOUR           # leftover partial downloads older than this are removed
LOCK_FILE = ".lock"


def make_logger() -> logging.Logger:
    log = logging.getLogger("smol_assist.acquire")
    if log.handlers:
        return log
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))  # journald adds the time
    log.addHandler(handler)
    log.setLevel(getattr(logging, os.getenv("SMOL_ASSIST_LOG_LEVEL", "INFO").upper(), logging.INFO))
    return log


logger = make_logger()


def _covers_start(record: dict[str, Any] | None) -> int:
    return record["covers"]["start"] if record else -1


class Acquirer:
    """One pass over the datasets. Mutates the state it is given."""

    def __init__(self, config: Config, client: CddisClient, state: dict[str, Any],
                 now: int | None = None):
        self.config = config
        self.client = client
        self.state = state
        self.now = int(time.time()) if now is None else now
        self.raw = config.data_dir / "raw"

    # --- the run ----------------------------------------------------------------------

    def run(self) -> bool:
        """Fetch what is due. False if the archive refused the token."""
        fetcher = self.state["fetcher"]
        fetcher["software"] = SOFTWARE_VERSION
        fetcher["token_expires"] = token_expiry(self.config.token)
        expires = fetcher["token_expires"]
        if expires is not None and expires - self.now < TOKEN_WARN_BEFORE:
            logger.warning("Earthdata token expires %s: generate a new one",
                           time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expires)))

        ok = True
        try:
            self._attempt(STATION_HOURLY, self._stations)
            self._attempt(GPS_HOURLY_MERGED, self._merged)
            self._attempt(MULTI_GNSS_DAILY, self._daily)
        except AuthError as exc:
            # Every further request would be refused the same way.
            logger.error("CDDIS refused the token: %s", exc)
            fetcher["auth_error"] = str(exc)
            fetcher["auth_error_time"] = self.now
            ok = False
        else:
            fetcher["auth_error"] = None

        self._prune()
        fetcher["last_run"] = self.now
        fetcher["last_run_ok"] = ok
        return ok

    def _attempt(self, key: str, step: Callable[[dict[str, Any]], bool]) -> None:
        """Run one dataset's step and record the outcome. AuthError passes through."""
        ds = self.state["datasets"].setdefault(key, {})
        try:
            requested = step(ds)
        except AuthError:
            ds["last_attempt"] = self.now
            raise
        except (FetchError, RinexError, OSError) as exc:
            logger.warning("%s: %s", key, exc)
            ds["last_attempt"] = self.now
            ds["last_error"] = str(exc)
            ds["last_error_time"] = self.now
            return
        if requested:
            ds["last_attempt"] = self.now
            ds["last_success"] = self.now

    # --- one file -------------------------------------------------------------------

    def _install(self, download: Download, rel: str, start: int, end: int,
                 expires: int) -> dict[str, Any]:
        """Check a downloaded file and move it into place; return its record.

        A file that fails the check is deleted and never replaces a good one.
        """
        assert download.path is not None
        try:
            summary = summarise(read_gzip_text(download.path))
        except RinexError as exc:
            download.path.unlink(missing_ok=True)
            raise RinexError(f"{rel}: {exc}") from exc
        dest = self.raw / rel
        os.chmod(download.path, 0o640)
        os.replace(download.path, dest)
        logger.info("acquired %s (%d bytes)", rel, download.size)
        return {
            "acquired": self.now,
            "bytes": download.size,
            "changed": self.now,
            "covers": {"end": end, "start": start},
            "expires": expires,
            "file": dest.name,
            "last_modified": download.last_modified,
            "last_modified_http": download.last_modified_http,
            "path": rel,
            "sha256": download.sha256,
            "summary": summary.as_dict(),
            "url": self.client.url(rel),
        }

    # --- per-station hourly files ---------------------------------------------------

    def _stations(self, ds: dict[str, Any]) -> bool:
        config = self.config
        ds["configured"] = list(config.stations)
        ds["min_fresh"] = config.min_fresh
        stations = ds.setdefault("stations", {})
        polls = ds.setdefault("polls", {})
        requested = False
        errors = []

        current = start_of(self.now, HOUR)
        for hour_start in (current - 3 * HOUR, current - 2 * HOUR, current - HOUR):
            hour_end = hour_start + HOUR
            key = str(hour_start)
            if self.now - hour_end > STATION_LOOKBACK:
                continue
            if not is_due(self.now, [hour_end], STATION_POLL_OFFSETS, polls.get(key)):
                continue
            polls[key] = self.now
            wanted = [s for s in config.stations
                      if _covers_start(stations.get(s, {}).get("file")) < hour_start]
            if not wanted:
                continue

            directory = station_dir(hour_start)
            names = self.client.list_dir(directory, "*_MN.rnx.gz") or []
            requested = True
            found: dict[str, str] = {}
            # Sorted, so a receiver file (_R_) is taken before a stream one (_S_).
            for name in sorted(names):
                parsed = station_file_hour(name)
                if parsed is not None and parsed[1] == hour_start:
                    found.setdefault(parsed[0], name)

            last_poll = self.now >= hour_end + STATION_POLL_OFFSETS[-1]
            for station in wanted:
                entry = stations.setdefault(station, {})
                name = found.get(station)
                if name is None:
                    if last_poll:
                        entry["missed"] = entry.get("missed", 0) + 1
                        entry["last_missed_hour"] = hour_start
                        logger.info("%s: no file for %s", station, directory)
                    continue
                rel = f"{directory}/{name}"
                try:
                    download = self.client.download(rel, (self.raw / rel).parent)
                    if download.status != "ok":
                        raise FetchError(f"{rel}: listed but {download.status}")
                    entry["file"] = self._install(download, rel, hour_start, hour_end,
                                                  hour_end + STATION_STALE_AFTER)
                except AuthError:
                    raise
                except (FetchError, RinexError, OSError) as exc:
                    errors.append(str(exc))

        if errors:
            raise FetchError("; ".join(errors))
        return requested

    # --- hourly merged GPS file -----------------------------------------------------

    def _merged(self, ds: dict[str, Any]) -> bool:
        hour = start_of(self.now, HOUR)
        if not is_due(self.now, [hour - HOUR, hour], MERGED_POLL_OFFSETS, ds.get("last_poll")):
            return False
        ds["last_poll"] = self.now

        today = start_of(self.now, DAY)
        days = [today] if self.now - today >= MERGED_YESTERDAY_FOR else [today, today - DAY]
        current = ds.get("file")
        for day in days:
            if _covers_start(current) > day:
                break   # never step back to an older day's file
            rel = merged_path(day)
            same_day = _covers_start(current) == day
            since = current.get("last_modified_http") if same_day else None
            download = self.client.download(rel, (self.raw / rel).parent, if_modified_since=since)
            if download.status == "not_found":
                continue
            if download.status == "not_modified":
                current["checked"] = self.now
                return True
            if same_day and download.sha256 == current["sha256"]:
                download.path.unlink(missing_ok=True)
                current["checked"] = self.now
                return True
            # Rewritten each hour: it lasts from its last change, not from its day.
            ds["file"] = self._install(download, rel, day, day + DAY,
                                       self.now + MERGED_STALE_AFTER)
            ds["file"]["checked"] = self.now
            return True
        if current is None or _covers_start(current) < days[-1]:
            raise FetchError(f"no hourly merged GPS file for {', '.join(merged_path(d) for d in days)}")
        return True

    # --- daily merged multi-GNSS file -----------------------------------------------

    def _daily(self, ds: dict[str, Any]) -> bool:
        polls = ds.setdefault("polls", {})
        today = start_of(self.now, DAY)
        yesterday = today - DAY
        held = _covers_start(ds.get("file"))

        targets = []
        if held < yesterday and self.now >= today + DAILY_FIRST_POLL:
            targets.append(yesterday)
        if held < yesterday - DAY:
            targets.append(yesterday - DAY)   # first run, or a missed day

        requested = False
        for day in targets:
            key = str(day)
            last = polls.get(key)
            if last is not None and self.now - last < DAILY_RETRY:
                continue
            polls[key] = self.now
            requested = True
            rel = daily_path(day)
            download = self.client.download(rel, (self.raw / rel).parent)
            if download.status != "ok":
                logger.info("%s: not there yet", rel)
                continue
            ds["file"] = self._install(download, rel, day, day + DAY, day + DAILY_STALE_AFTER)
            break
        return requested

    # --- housekeeping ---------------------------------------------------------------

    def _prune(self) -> None:
        """Drop old schedule bookkeeping and old files under raw/."""
        for ds in self.state["datasets"].values():
            polls = ds.get("polls")
            if polls:
                for key in [k for k in polls if int(k) < self.now - POLL_HISTORY]:
                    del polls[key]

        keep = set()
        for ds in self.state["datasets"].values():
            if ds.get("file"):
                keep.add(ds["file"]["path"])
            for entry in ds.get("stations", {}).values():
                if entry.get("file"):
                    keep.add(entry["file"]["path"])

        if not self.raw.is_dir():
            return
        cutoff = self.now - self.config.keep_days * DAY
        for root, dirs, files in os.walk(self.raw, topdown=False):
            for name in files:
                path = Path(root) / name
                rel = path.relative_to(self.raw).as_posix()
                try:
                    age_limit = self.now - PART_MAX_AGE if name.startswith(".part-") else cutoff
                    if rel not in keep and path.stat().st_mtime < age_limit:
                        path.unlink()
                except OSError as exc:
                    logger.warning("cannot remove %s: %s", path, exc)
            for name in dirs:
                try:
                    (Path(root) / name).rmdir()   # only succeeds when empty
                except OSError:
                    pass


# --- command line ---------------------------------------------------------------------

def _client(config: Config) -> CddisClient:
    return CddisClient(config.base_url, config.token, config.user_agent, config.timeout_s)


def cmd_run(config: Config) -> int:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    with open(config.data_dir / LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("another run holds the lock; nothing to do")
            return 0
        try:
            state = read_state(config.data_dir)
        except (OSError, ValueError) as exc:
            # The state is a cache of what is on disk: starting again only costs requests.
            logger.error("state file unreadable, starting afresh: %s", exc)
            state = empty_state()
        ok = Acquirer(config, _client(config), state).run()
        write_state(config.data_dir, state)
    return 0 if ok else 1


def cmd_check(config: Config) -> int:
    print(f"data_dir   {config.data_dir}")
    print(f"archive    {config.base_url}")
    print(f"stations   {', '.join(config.stations) or '(none)'} (min_fresh {config.min_fresh})")
    expires = token_expiry(config.token)
    print("token      expires " + (time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expires))
                                   if expires else "(unknown: not a JWT)"))
    hour = start_of(int(time.time()), HOUR) - 2 * HOUR
    try:
        names = _client(config).list_dir(station_dir(hour), "*_MN.rnx.gz")
    except FetchError as exc:
        print(f"archive    FAILED: {exc}")
        return 1
    print(f"archive    OK: {len(names or [])} mixed navigation files in {station_dir(hour)}")
    return 0


def cmd_stations(config: Config, hour_text: str | None) -> int:
    if hour_text:
        try:
            tm = time.strptime(hour_text, "%Y-%j-%H")
        except ValueError:
            print("hour must be YYYY-DDD-HH (UTC)", file=sys.stderr)
            return 2
        hour = timegm(tm)
    else:
        hour = start_of(int(time.time()), HOUR) - 2 * HOUR
    directory = station_dir(hour)
    try:
        names = _client(config).list_dir(directory, "*_MN.rnx.gz")
    except FetchError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    stations = sorted({p[0] for p in map(station_file_hour, names or []) if p})
    print(f"{directory}: {len(stations)} stations ('*' configured)")
    for station in stations:
        print(("* " if station in config.stations else "  ") + station)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="smol_assist.acquire", description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=os.getenv("SMOL_ASSIST_CONFIG", DEFAULT_CONFIG_PATH))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="fetch what is due (the timer runs this)")
    sub.add_parser("check", help="check the configuration and the token")
    stations = sub.add_parser("stations", help="list stations with hourly mixed nav files")
    stations.add_argument("hour", nargs="?", help="YYYY-DDD-HH, UTC (default: two hours ago)")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2
    if args.command == "run":
        return cmd_run(config)
    if args.command == "check":
        return cmd_check(config)
    return cmd_stations(config, args.hour)


if __name__ == "__main__":
    sys.exit(main())
