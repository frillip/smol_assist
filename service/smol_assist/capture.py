#!/usr/bin/env python3
"""Record the ephemeris frames from one NTRIP mountpoint to a file, for checking decoders.

    python -m smol_assist.capture [--config PATH] [--mount NAME] [--seconds N] OUTPUT

Connects the same way the ingest service does (same [ntrip] section, https
only) and writes every CRC-valid frame of message 1019, 1020, 1042, 1044,
1045 or 1046 to OUTPUT, whole (preamble, length, payload, CRC), one after
another. Nothing else from the stream is kept. The file is what
tests/test_rtcm_pyrtcm.py reads to compare this package's decoder with
pyrtcm's, field by field:

    SMOL_ASSIST_RTCM_CAPTURE=OUTPUT .venv/bin/python -m pytest tests/test_rtcm_pyrtcm.py

The broadcast ephemerides in the file are public data; it holds no
credentials and nothing about the caster account.

The caster may limit connections per account: if the ingest service is
streaming the same mountpoint, stop it first or pick another mountpoint.
"""

from __future__ import annotations

import argparse
import collections
import os
import sys
import time
from pathlib import Path

import requests

from . import rtcm
from .config import DEFAULT_CONFIG_PATH, ConfigError, load_config
from .ingest import _AuthFailed, check_stream, ntrip_session, ntrip_url

KEEP = {1019, 1020, 1042, 1044, 1045, 1046}


def capture(cfg, mount: str, seconds: int, output: Path) -> int:
    counts: collections.Counter[int] = collections.Counter()
    framer = rtcm.Framer()
    deadline = time.monotonic() + seconds
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(output.name + ".part")
    with ntrip_session() as session:
        with session.get(ntrip_url(cfg, mount), auth=(cfg.username, cfg.password), stream=True,
                         timeout=(15, cfg.timeout_s)) as response:
            check_stream(response)
            print(f"{mount}: connected, recording for {seconds} s", file=sys.stderr)
            try:
                with tmp.open("wb") as out:
                    for chunk in response.iter_content(chunk_size=None):
                        for payload in framer.feed(chunk):
                            number = rtcm.message_type(payload)
                            if number in KEEP:
                                out.write(rtcm.frame(payload))
                                counts[number] += 1
                        if time.monotonic() >= deadline:
                            break
            except KeyboardInterrupt:
                print("interrupted: keeping what was recorded", file=sys.stderr)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
    tmp.replace(output)
    print(f"{output}: " + ", ".join(f"{n}: {counts[n]}" for n in sorted(KEEP))
          + f"; CRC errors {framer.crc_errors}", file=sys.stderr)
    return 0 if counts else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="smol_assist.capture", description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=os.getenv("SMOL_ASSIST_CONFIG", DEFAULT_CONFIG_PATH))
    parser.add_argument("--mount", help="mountpoint (default: the first configured)")
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    if not config.ntrip:
        print("no [ntrip] section in the configuration", file=sys.stderr)
        return 2
    mount = args.mount or config.ntrip.mountpoints[0]
    try:
        return capture(config.ntrip, mount, args.seconds, args.output)
    except (_AuthFailed, requests.RequestException, OSError, ValueError) as exc:
        print(f"{mount}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
