#!/usr/bin/env python3
"""The ingest service: owns the store, feeds it from NTRIP and RINEX, writes its snapshot.

    python -m smol_assist.ingest [--config PATH]
    python -m smol_assist.ingest [--config PATH] --probe SECONDS

Long-running (systemd, Restart=always). Three kinds of work, one store:
- one thread per NTRIP mountpoint: RTCM 3 frames to records, as they arrive;
- the main loop, every minute: RINEX files the fetcher has added or rewritten
  under <data_dir>/raw/, to records and parameter sets;
- the main loop, when something changed (at most every SNAPSHOT_MIN s) and at
  least every SNAPSHOT_MAX s as a heartbeat: the store, with the services'
  status, to <data_dir>/store.json for the web service.

At start it loads the last snapshot, so a restart serves at once.

--probe connects to each configured mountpoint for SECONDS without writing
anything, on top of the current snapshot, and prints what arrived: message
types, satellites per system minute by minute (how long a full set takes),
and how the stream's records compare with the RINEX ones already stored.
Run it as the smol-assist user while the service is stopped, or alongside it
(the caster may limit connections per account).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import requests

from . import SOFTWARE_VERSION, rinex_nav, rtcm
from .config import DEFAULT_CONFIG_PATH, ConfigError, NtripConfig, load_config
from .rinex import RinexError, read_gzip_text
from .store import STORE_FILE, Store, snapshot_text, write_snapshot

logger = logging.getLogger("smol_assist.ingest")

SCAN_EVERY = 60
SNAPSHOT_MIN = 15
SNAPSHOT_MAX = 60
PRUNE_EVERY = 3600
RINEX_MAX_AGE = 30 * 3600          # files older than this (by mtime) are not read again
BACKOFF_START, BACKOFF_MAX = 5, 300
AUTH_BACKOFF = 3600


def _setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger("smol_assist")
    root.addHandler(handler)
    root.setLevel(getattr(logging, os.getenv("SMOL_ASSIST_LOG_LEVEL", "INFO").upper(), logging.INFO))


class Ingest:
    def __init__(self, data_dir: Path, ntrip: NtripConfig | None):
        self.data_dir = data_dir
        self.raw = data_dir / "raw"
        self.ntrip = ntrip
        self.lock = threading.Lock()       # guards store, status, dirty
        self.stop = threading.Event()
        self.store = Store()
        self.dirty = False
        self.ingested: dict[str, list[int]] = {}       # raw path -> [size, mtime_ns]
        self.started = int(time.time())
        self.status: dict[str, Any] = {
            "ntrip": {},
            "rinex": {"files": 0, "last_file": None, "last_file_time": None, "last_scan": None,
                      "last_error": None},
        }
        self._load()

    # --- snapshot -------------------------------------------------------------------------

    def _load(self) -> None:
        path = self.data_dir / STORE_FILE
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            self.store = Store.from_json(snapshot)
            self.ingested = snapshot.get("ingested", {})
            logger.info("loaded %d records from %s", len(self.store.entries), path)
        except FileNotFoundError:
            logger.info("no snapshot yet: starting empty")
        except (OSError, ValueError, KeyError) as exc:
            logger.error("snapshot unreadable, starting empty: %s", exc)

    def write(self, now: int) -> None:
        # Serialised while the lock is held: the payload shares the store's objects,
        # which the NTRIP threads change as frames arrive.
        with self.lock:
            text = snapshot_text(self.store.to_json({
                "generated": now,
                "ingested": self.ingested,
                "status": {**self.status, "ingest": {"software": SOFTWARE_VERSION, "started": self.started}},
            }))
            self.dirty = False
        write_snapshot(self.data_dir, text)

    # --- RINEX ----------------------------------------------------------------------------

    def scan(self, now: int) -> None:
        """Read RINEX files added or rewritten since the last scan."""
        if not self.raw.is_dir():
            return
        seen = set()
        for path in sorted(self.raw.rglob("*")):
            name = path.name
            if not path.is_file() or name.startswith(".") or not name.endswith(".gz"):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            rel = path.relative_to(self.raw).as_posix()
            seen.add(rel)
            signature = [st.st_size, st.st_mtime_ns]
            if self.ingested.get(rel) == signature or st.st_mtime < now - RINEX_MAX_AGE:
                continue
            try:
                parsed = rinex_nav.parse(read_gzip_text(path), f"rinex:{name}", int(st.st_mtime),
                                         self.store.leap)
            except (RinexError, ValueError, IndexError, StopIteration) as exc:
                logger.warning("%s: unreadable: %s", rel, exc)
                with self.lock:
                    self.status["rinex"]["last_error"] = f"{rel}: {exc}"
                self.ingested[rel] = signature
                continue
            with self.lock:
                outcomes = self.store.add_many(parsed.params + parsed.ephemerides, now)
                self.ingested[rel] = signature
                self.status["rinex"].update(files=self.status["rinex"]["files"] + 1,
                                            last_file=rel, last_file_time=now)
                self.dirty = True
            logger.info("%s: %s", rel, ", ".join(f"{k} {v}" for k, v in sorted(outcomes.items())))
        with self.lock:
            for rel in [r for r in self.ingested if r not in seen]:
                del self.ingested[rel]                  # pruned by the fetcher
            self.status["rinex"]["last_scan"] = now

    # --- NTRIP ----------------------------------------------------------------------------

    def _mount_status(self, mount: str) -> dict[str, Any]:
        return self.status["ntrip"].setdefault(mount, {
            "connected": False, "connected_since": None, "last_frame": None, "frames": 0, "bytes": 0,
            "crc_errors": 0, "messages": {}, "records": {}, "reconnects": 0,
            "last_error": None, "last_error_time": None,
        })

    def ntrip_loop(self, mount: str) -> None:
        cfg = self.ntrip
        assert cfg is not None
        session = ntrip_session()
        url = ntrip_url(cfg, mount)
        backoff = BACKOFF_START
        while not self.stop.is_set():
            try:
                self._stream(session, url, mount, cfg)
                backoff = BACKOFF_START                # a clean end: the caster closed
            except _AuthFailed as exc:
                self._ntrip_error(mount, str(exc))
                backoff = AUTH_BACKOFF
            except (requests.RequestException, OSError, ValueError) as exc:
                self._ntrip_error(mount, str(exc))
            with self.lock:
                st = self._mount_status(mount)
                st["connected"] = False
                st["reconnects"] += 1
            if self.stop.wait(backoff):
                break
            backoff = min(backoff * 2, BACKOFF_MAX)

    def _ntrip_error(self, mount: str, message: str) -> None:
        logger.warning("ntrip %s: %s", mount, message)
        with self.lock:
            st = self._mount_status(mount)
            st["last_error"], st["last_error_time"] = message, int(time.time())

    def _stream(self, session: requests.Session, url: str, mount: str, cfg: NtripConfig) -> None:
        with session.get(url, auth=(cfg.username, cfg.password), stream=True,
                         timeout=(15, cfg.timeout_s)) as response:
            check_stream(response)
            logger.info("ntrip %s: connected", mount)
            with self.lock:
                st = self._mount_status(mount)
                st["connected"], st["connected_since"] = True, int(time.time())
            framer = rtcm.Framer()
            for chunk in response.iter_content(chunk_size=None):
                if self.stop.is_set():
                    return
                if chunk:
                    self._frames(mount, framer, chunk)

    def _frames(self, mount: str, framer: rtcm.Framer, chunk: bytes) -> None:
        payloads = framer.feed(chunk)
        now = int(time.time())
        source = f"ntrip:{mount}"
        with self.lock:
            st = self._mount_status(mount)
            st["bytes"] += len(chunk)
            st["crc_errors"] = framer.crc_errors
            for payload in payloads:
                st["frames"] += 1
                st["last_frame"] = now
                try:
                    number, records = rtcm.to_records(payload, source, now, self.store.leap)
                except ValueError as exc:
                    number, records = rtcm.message_type(payload), []
                    st["last_error"], st["last_error_time"] = f"message {number}: {exc}", now
                key = str(number)
                st["messages"][key] = st["messages"].get(key, 0) + 1
                for outcome, count in self.store.add_many(records, now).items():
                    st["records"][outcome] = st["records"].get(outcome, 0) + count
                    if outcome not in ("duplicate", "old", "param_kept"):
                        self.dirty = True          # disputes and jumps too: withdraw at once

    # --- main loop ------------------------------------------------------------------------

    def run(self) -> None:
        threads = []
        if self.ntrip:
            for mount in self.ntrip.mountpoints:
                thread = threading.Thread(target=self.ntrip_loop, args=(mount,), name=f"ntrip-{mount}",
                                          daemon=True)
                thread.start()
                threads.append(thread)
        else:
            logger.info("no [ntrip] section: RINEX only")
        last_scan = last_write = last_prune = 0
        while not self.stop.is_set():
            now = int(time.time())
            if now - last_scan >= SCAN_EVERY:
                self.scan(now)
                last_scan = now
            if now - last_prune >= PRUNE_EVERY:
                with self.lock:
                    dropped = self.store.prune(now)
                    self.dirty = self.dirty or bool(dropped)
                last_prune = now
            if (self.dirty and now - last_write >= SNAPSHOT_MIN) or now - last_write >= SNAPSHOT_MAX:
                try:
                    self.write(now)
                except OSError as exc:
                    logger.error("snapshot not written: %s", exc)
                last_write = now
            self.stop.wait(1)
        self.write(int(time.time()))
        logger.info("stopped")


def ntrip_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"Ntrip-Version": "Ntrip/2.0",
                            "User-Agent": f"NTRIP smol-assist/{SOFTWARE_VERSION}"})
    return session


def ntrip_url(cfg: NtripConfig, mount: str) -> str:
    # TRUST: https only, so the credentials and the stream are protected in transit.
    return f"https://{cfg.host}:{cfg.port}/{mount}"


def check_stream(response: Any) -> None:
    """Raise unless the caster answered with a data stream."""
    if response.status_code in (401, 403):
        raise _AuthFailed(f"HTTP {response.status_code}: credentials refused")
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    if "sourcetable" in response.headers.get("Content-Type", ""):
        raise ValueError("the caster sent its sourcetable: no such mountpoint")


class _AuthFailed(Exception):
    pass


def probe(ingest: Ingest, seconds: int) -> int:
    """Stream for a while, write nothing, report."""
    if not ingest.ntrip:
        print("no [ntrip] section in the configuration")
        return 2
    for mount in ingest.ntrip.mountpoints:
        threading.Thread(target=ingest.ntrip_loop, args=(mount,), daemon=True).start()
    start = time.time()
    print("minute  " + "  ".join(f"{s:>4}" for s in ("gps", "gal", "bds", "qzss", "glo")) + "   satellites seen on NTRIP")
    minute = 0
    while time.time() - start < seconds:
        ingest.stop.wait(min(60, seconds - (time.time() - start)))
        minute += 1
        with ingest.lock:
            seen = {s: len({en.eph.sv for en in ingest.store.entries.values()
                            if en.eph.system == s and any(x.startswith("ntrip:") for x in en.sources)})
                    for s in ("gps", "gal", "bds", "qzss", "glo")}
        print(f"{minute:6d}  " + "  ".join(f"{n:4d}" for n in seen.values()))
    ingest.stop.set()
    with ingest.lock:
        print(json.dumps({"ntrip": ingest.status["ntrip"], "agreement": ingest.store.agreement,
                          "events": ingest.store.events[-20:]}, indent=1, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="smol_assist.ingest", description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=os.getenv("SMOL_ASSIST_CONFIG", DEFAULT_CONFIG_PATH))
    parser.add_argument("--probe", type=int, metavar="SECONDS", help="stream, report, write nothing")
    args = parser.parse_args(argv)
    _setup_logging()
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2
    ingest = Ingest(config.data_dir, config.ntrip)
    if args.probe:
        return probe(ingest, args.probe)
    signal.signal(signal.SIGTERM, lambda *_: ingest.stop.set())
    signal.signal(signal.SIGINT, lambda *_: ingest.stop.set())
    ingest.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
