#!/usr/bin/env python3
"""smol-assist-inject: assistance for a u-blox receiver from the smol-assist service.

    python -m smol_assist_client.inject [--config /etc/smol-assist/client.toml] [options]

A field client: fetches content=fields, builds the MGA frames
here with the shared encoder, and writes them to the receiver, through gpsd
(the default, as ubxtool does) or straight to the device (serial mode).
Settings come from the configuration file (deploy/client.toml.example), then
the command line.

What it does, in order:
 1. asks the receiver who it is (MON-VER) and whether it has a fix (NAV-STATUS);
    with a fix it stops there, unless --force;
 2. checks this host's time with chrony: without synchronised time it sends
    nothing (a receiver given ephemerides with the wrong time is worse off);
 3. fetches /assist with the position rounded to [privacy] precision decimals
    (0.1 degree by default: the service needs no more), checks `generated`
    against our clock, keeps items valid for 10 more minutes that this
    receiver takes;
 4. turns on CFG-NAVSPG-ACKAIDING (RAM only), sends MGA-INI-TIME_UTC, then
    MGA-INI-POS_LLH with the precise position (it never leaves this host),
    then the frames, each answered by its MGA-ACK; puts ACKAIDING back.

Exit status: 0 done (or the receiver has a fix), 1 the receiver refused or
missed frames, 2 bad arguments or configuration, 3 our time is not trusted,
4 the service or the receiver could not be reached.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
import sys
import time

from smol_assist import ubx_mga

from . import CLIENT_VERSION, config, fetch, frames, timesrc
from .receiver import Receiver, ReceiverError, SendReport
from .transport import DeviceTransport, GpsdTransport, TransportError


# MGA-INI-TIME_UTC is stamped when built and applied on receipt ("on receipt", no EXTINT
# pulse), so the accuracy sent must cover the trip: building, gpsd, USB or UART, and the
# receiver's own queue. Claiming less than that misleads the receiver.
TIME_TRANSIT_ALLOWANCE = 0.05


def log(*parts) -> None:
    print(*parts, file=sys.stderr, flush=True)


def open_transport(s: config.Settings):
    if s.mode == "serial":
        return DeviceTransport(s.device, s.baud)
    host, _, port = s.gpsd.rpartition(":")
    return GpsdTransport(host, int(port), s.device)


def inject(rx: Receiver, assistance: list[tuple[str, bytes]], host: timesrc.HostTime | None,
           leap: int | None, position: tuple[float, float, float, float] | None,
           ack_timeout: float = 1.5, window: int = 1,
           transit: float = TIME_TRANSIT_ALLOWANCE) -> SendReport:
    """Time, position, then the assistance frames, paced by MGA-ACK; ACKAIDING put back after.
    host None: no time is sent (only for a receiver that already knows the time)."""
    previous = rx.get_ackaiding()
    if not previous:
        rx.set_ackaiding(1)
    try:
        rx.drain()
        first: list[tuple[str, bytes]] = []
        if host is not None:
            first.append(("INI-TIME_UTC", ubx_mga.time_utc(time.time(), host.accuracy_s + transit,
                                                           leap)))
        if position is not None:
            lat, lon, alt, acc = position
            first.append(("INI-POS_LLH", ubx_mga.pos_llh(lat, lon, alt, acc)))
        # In order, so the time is taken first; with a window both go at once.
        report = rx.send_assistance(first, ack_timeout, window=window)
        more = rx.send_assistance(assistance, ack_timeout, window=window)
        report.sent += more.sent
        report.accepted += more.accepted
        report.refused += more.refused
        report.unacknowledged += more.unacknowledged
        report.timings += more.timings
        return report
    finally:
        if not previous:
            rx.set_ackaiding(0)


def print_timings(timings: list[tuple[str, int, float]], log) -> None:
    """Each frame's last write to its MGA-ACK: the spread, the slowest, the repeats."""
    if not timings:
        return
    seconds = sorted(t for _, _, t in timings)
    def at(q):
        return seconds[min(len(seconds) - 1, int(q * len(seconds)))]
    log(f"  MGA-ACK after: median {at(0.5) * 1e3:.0f} ms, 90% {at(0.9) * 1e3:.0f} ms, "
        f"max {seconds[-1] * 1e3:.0f} ms, over {len(seconds)} frames")
    for what, writes, t in timings:
        if what.startswith("INI-"):
            log(f"  {what}: {t * 1e3:.0f} ms")
    again = [what for what, writes, _ in timings if writes > 1]
    if again:
        log(f"  written again ({len(again)}): {', '.join(again[:8])}{' ...' if len(again) > 8 else ''}")
    for what, writes, t in sorted(timings, key=lambda x: -x[2])[:5]:
        log(f"  slowest: {what} {t * 1e3:.0f} ms ({writes} writes)")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="smol-assist-inject", description=__doc__.splitlines()[1],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    config.add_arguments(p)
    p.add_argument("--force", action="store_true", help="inject even if the receiver has a fix")
    p.add_argument("--timing", action="store_true", help="print how long each MGA-ACK took")
    p.add_argument("--dry-run", action="store_true", help="fetch and build, print, write nothing")
    p.add_argument("--json", action="store_true", help="print a JSON summary on stdout")
    args = p.parse_args(argv)
    try:
        s = config.from_arguments(args)
    except config.ConfigError as exc:
        log(f"configuration: {exc}")
        return 2
    log(f"settings: {s.describe()} ({s.source})")
    for note in s.notes:
        log(f"  note: {note}")

    rx = None
    transport = None
    try:
        identity = None
        if not args.dry_run:
            transport = open_transport(s)
            rx = Receiver(transport, log)
            identity = rx.identity()
            log(f"receiver: {identity.module} {identity.firmware} protocol {identity.protocol} "
                f"({identity.family}), {identity.gnss}")
            has_fix, _, _ = rx.fix()
            if has_fix and not args.force:
                log("the receiver has a fix: nothing to do (--force to inject anyway)")
                return 0

        if s.time_accuracy_s is not None:
            host = timesrc.HostTime(True, s.time_accuracy_s, "as configured")
        else:
            host = timesrc.from_chrony()
        log(f"host time: {'trusted' if host.synchronised else 'NOT trusted'}, "
            f"bound {host.accuracy_s * 1e3:.3f} ms ({host.source})")
        if not host.synchronised:
            log("not sending ephemerides without trusted time")
            return 3

        lat, lon = (s.latitude, s.longitude) if s.precision is not None else (None, None)
        req = fetch.Request(s.server, s.gnss, lat, lon, s.precision, ("fields",), plain_http=s.plain_http)
        answer = fetch.fetch(req)
        now = time.time()
        fetch.check_generated(answer, now)
        items = [i for i in fetch.items(answer) if fetch.usable(i, now)]
        built = frames.build(items, identity.takes if identity else None)
        leap = frames.leap_seconds(items)
        log(f"service: {len(built.frames)} frames to send, {len(built.skipped)} skipped; "
            f"expires in {(answer.get('expires', now) - now) / 60:.0f} min")
        for what, why in built.skipped:
            log(f"  skipped {what}: {why}")

        if args.dry_run:
            for what, frame in built.frames:
                print(f"{what:24s} {frame.hex()}")
            return 0

        started = time.monotonic()
        report = inject(rx, built.frames, host, leap, s.position, s.ack_timeout_s, s.window, s.transit_s)
        elapsed = time.monotonic() - started
        log(f"sent {report.sent}, accepted {report.accepted}, refused {len(report.refused)}, "
            f"unacknowledged {len(report.unacknowledged)} in {elapsed:.1f} s")
        if args.timing:
            print_timings(report.timings, log)
        if report.refused:
            reasons = Counter(meaning for _, _, meaning in report.refused)
            log("  refused: " + "; ".join(f"{n} {why} (e.g. {next(w for w, _, m in report.refused if m == why)})"
                                         for why, n in reasons.most_common()))
        if args.json:
            print(json.dumps({"client": CLIENT_VERSION, "receiver": identity.__dict__ if identity else None,
                              "accepted": report.accepted, "sent": report.sent,
                              "refused": report.refused, "unacknowledged": report.unacknowledged,
                              "skipped": built.skipped, "expires": answer.get("expires")}, indent=1))
        return 0 if not report.refused and not report.unacknowledged else 1
    except fetch.FetchError as exc:
        log(f"service: {exc}")
        return 4
    except (TransportError, ReceiverError, OSError) as exc:
        log(f"receiver: {exc}")
        return 4
    finally:
        if transport is not None:
            transport.close()


if __name__ == "__main__":
    sys.exit(main())
