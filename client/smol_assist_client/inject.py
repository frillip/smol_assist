#!/usr/bin/env python3
"""smol-assist-inject: assistance for a u-blox receiver from the SmolAssist service.

    python -m smol_assist_client.inject [--config /etc/smol-assist/client.toml] [options]

A field client: fetches content=fields, builds the MGA frames
here with the shared encoder, and writes them to the receiver, through gpsd
(the default, as ubxtool does) or straight to the device (serial mode).
Settings come from the configuration file (deploy/client.toml.example), then
the command line.

What it does, in order:
 1. asks the receiver who it is (MON-VER) and whether it has a fix (NAV-STATUS);
    with a fix it stops there, unless --force. Without one, and with --state
    (the unit's), it fetches only if the receiver started since it was last
    assisted, or that set is due again (state.py): the unit runs it every minute;
 2. checks this host's time with chrony: without synchronised time it sends
    nothing (a receiver given ephemerides with the wrong time is worse off);
 3. fetches /assist with the position rounded to [privacy] precision decimals
    (0.1 degree by default: the service needs no more), checks `generated`
    against our clock, keeps items valid for 10 more minutes that this
    receiver takes;
 4. turns on CFG-NAVSPG-ACKAIDING (RAM only), sends MGA-INI-TIME_UTC (built
    afresh at each write), then MGA-INI-POS_LLH with the precise position (it
    never leaves this host), then the frames, each answered by its MGA-ACK;
    puts ACKAIDING back. Nothing after the time unless the receiver takes it,
    and nothing at all if our clock stepped since step 2;
 5. with --state, remembers the set as assisted only if an ephemeris was
    taken; otherwise a failure, tried again in 5 minutes (an hour if the
    receiver takes none of these messages), or at once after a restart.

Exit status: 0 done (or the receiver has a fix), 1 the receiver refused or
missed frames, or did not take the time, 2 bad arguments or configuration,
3 our time is not trusted, 4 the service or the receiver could not be
reached.
"""
from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path
import sys
import time

from smol_assist import ubx_mga

from . import CLIENT_VERSION, config, fetch, frames, state, timesrc
from .receiver import Receiver, ReceiverError, SendReport
from .transport import DeviceTransport, GpsdTransport, TransportError


# MGA-INI-TIME_UTC is stamped when built and applied on receipt ("on receipt", no EXTINT
# pulse), so the accuracy sent must cover the trip: building, gpsd, USB or UART, and the
# receiver's own queue. Claiming less than that misleads the receiver.
TIME_TRANSIT_ALLOWANCE = 0.05

# MGA-ACK infoCodes meaning the receiver does not take these messages at all (version,
# size, type): trying again in five minutes would fare no better.
INCOMPATIBLE = {2, 3, 6}
RETRY_AFTER_INCOMPATIBLE = 3600


def outcome(report: SendReport, sent_ephemerides: int) -> tuple[bool, float | None, str]:
    """(assisted, retry_after for a failure, what to say). Assisted only if at least one
    ephemeris was taken: then the set is remembered until it is due. Otherwise a failure,
    tried again in five minutes (state.RETRY_AFTER_FAILURE), or in an hour if every
    refusal says the receiver cannot take these messages."""
    taken = sum(1 for what in report.taken if " ephemeris" in what)
    if report.stopped is None and taken:
        return True, None, f"{taken} of {sent_ephemerides} ephemerides taken"
    why = report.stopped or (f"no ephemeris taken (of {sent_ephemerides})" if sent_ephemerides
                             else "no ephemeris for this receiver in the set")
    codes = {code for _, code, _ in report.refused}
    if codes and codes <= INCOMPATIBLE:
        return False, RETRY_AFTER_INCOMPATIBLE, why + ": the receiver does not take these messages"
    return False, None, why


def _to_journal() -> bool:
    """stderr is the journal (systemd sets JOURNAL_STREAM to its device and inode)."""
    stream = os.environ.get("JOURNAL_STREAM")
    if not stream:
        return False
    try:
        st = os.fstat(sys.stderr.fileno())
    except (OSError, ValueError):
        return False
    return stream == f"{st.st_dev}:{st.st_ino}"


JOURNAL = _to_journal()
ERR, NOTICE, DEBUG = 3, 5, 7


def log(*parts, level: int = NOTICE) -> None:
    """To stderr. In the journal with a priority: the unit keeps notice and above
    (LogLevelMax=notice), so a run that does nothing (the receiver has a fix, or
    was just assisted) leaves no lines; one that fetches or fails says so."""
    text = " ".join(str(p) for p in parts)
    if JOURNAL:
        text = "\n".join(f"<{level}>{line}" for line in text.split("\n"))
    print(text, file=sys.stderr, flush=True)


def debug(*parts) -> None:
    log(*parts, level=DEBUG)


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
    host None: no time is sent (only for a receiver that already knows the time).

    The time is built afresh at each write, so a copy written again after a lost ACK
    is not stale. Unless the receiver takes it, nothing else is sent (report.stopped):
    ephemerides without the time are refused, and the session would be wasted. Nor is
    anything sent if our clock moved more than its bound since it was checked."""
    previous = rx.get_ackaiding()
    if not previous:
        rx.set_ackaiding(1)
    try:
        rx.drain()
        first: list[tuple[str, object]] = []
        if host is not None:
            moved = host.stepped()
            if abs(moved) > host.accuracy_s + timesrc.STEP_ALLOWANCE_S:
                report = SendReport()
                report.stopped = f"this host's clock moved {moved * 1e3:.0f} ms since it was checked"
                return report
            # TRUST: stamped as it is written, each time it is written.
            first.append(("INI-TIME_UTC", lambda: ubx_mga.time_utc(time.time(), host.accuracy_s + transit,
                                                                   leap)))
        if position is not None:
            lat, lon, alt, acc = position
            first.append(("INI-POS_LLH", ubx_mga.pos_llh(lat, lon, alt, acc)))
        # In order, so the time is taken first; with a window both go at once.
        report = rx.send_assistance(first, ack_timeout, window=window)
        if host is not None and "INI-TIME_UTC" not in report.taken:
            refused = [f"{meaning} ({code})" for what, code, meaning in report.refused if what == "INI-TIME_UTC"]
            report.stopped = ("the receiver refused the time: " + refused[0] if refused
                              else "the receiver did not acknowledge the time")
            return report
        more = rx.send_assistance(assistance, ack_timeout, window=window)
        report.sent += more.sent
        report.accepted += more.accepted
        report.refused += more.refused
        report.unacknowledged += more.unacknowledged
        report.timings += more.timings
        report.taken += more.taken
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
    p.add_argument("--state", type=Path, metavar="FILE",
                   help="remember fetches here, so a run every minute fetches only when the receiver "
                        "was reset or its set is due again (the unit passes one)")
    args = p.parse_args(argv)
    try:
        s = config.from_arguments(args)
    except config.ConfigError as exc:
        log(f"configuration: {exc}")
        return 2
    return run(s, state_path=args.state, force=args.force, dry_run=args.dry_run,
               timing=args.timing, as_json=args.json)


def run(s: config.Settings, *, state_path: Path | None = None, force: bool = False,
        dry_run: bool = False, timing: bool = False, as_json: bool = False,
        rx: Receiver | None = None, known: dict | None = None) -> int:
    """One check of the receiver and, if it needs it, one fetch and injection; the exit
    status above. rx: a receiver already open (the watcher's, in serial mode); otherwise
    the transport is opened here and closed after. known: the watcher's memory of the
    receiver's identity (MON-VER), filled on the first check and used after."""
    args = argparse.Namespace(state=state_path, force=force, dry_run=dry_run, timing=timing, json=as_json)
    settings_line = f"settings: {s.describe()} ({s.source})"
    debug(settings_line)
    for note in s.notes:
        debug(f"  note: {note}")

    transport = None
    memory = state.load(args.state) if not args.dry_run else state.State()
    receiver_start = None
    try:
        identity = None
        if not args.dry_run:
            if rx is None:
                transport = open_transport(s)
                rx = Receiver(transport, log)
            identity = known.get("identity") if known is not None else None
            if identity is None:
                identity = rx.identity()
                if known is not None:
                    known["identity"] = identity
            receiver_line = (f"receiver: {identity.module} {identity.firmware} protocol {identity.protocol} "
                             f"({identity.family}), {identity.gnss}")
            debug(receiver_line)
            has_fix, _, msss = rx.fix()
            receiver_start = time.time() - msss / 1000
            if has_fix and not args.force:
                debug("the receiver has a fix: nothing to do (--force to inject anyway)")
                return 0
            go, why = state.decide(memory, time.time(), receiver_start)
            if args.state is not None and not go and not args.force:
                debug(f"no fix, but {why}")
                return 0
            # From here the run does something: in the journal, its context goes in too
            # (on a terminal those lines are already there).
            if JOURNAL:
                log(settings_line)
                log(receiver_line)
            log(f"no fix{'' if args.state is None else ': ' + why}" if not has_fix else "--force: assisting with a fix")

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
        sent_ephemerides = sum(1 for what, _ in built.frames if " ephemeris" in what)
        assisted, retry_after, summary = outcome(report, sent_ephemerides)
        # Assisted (an ephemeris taken): remembered until the set is due, since the same set
        # again a minute later would fare no better. Not taken: a failure, tried again in
        # five minutes (an hour if the receiver takes none of these messages), or at once
        # if the receiver restarts. A run cut short (the receiver lost) is not remembered.
        if args.state is not None:
            if assisted:
                state.save(args.state, state.after_assist(receiver_start, now, answer.get("expires")))
            else:
                state.save(args.state, state.after_failure(memory, receiver_start, time.time(), retry_after))
        log(f"sent {report.sent}, accepted {report.accepted}, refused {len(report.refused)}, "
            f"unacknowledged {len(report.unacknowledged)} in {elapsed:.1f} s: {summary}")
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
                              "skipped": built.skipped, "expires": answer.get("expires"),
                              "assisted": assisted, "outcome": summary}, indent=1))
        if report.stopped is not None:
            log(f"stopped: {report.stopped}")
        return 0 if assisted and not report.refused and not report.unacknowledged else 1
    except fetch.FetchError as exc:
        log(f"service: {exc}")
        if args.state is not None and receiver_start is not None:
            state.save(args.state, state.after_failure(memory, receiver_start, time.time(), exc.retry_after))
        return 4
    except (TransportError, ReceiverError, OSError) as exc:
        log(f"receiver: {exc}")
        return 4
    finally:
        if transport is not None:
            transport.close()


if __name__ == "__main__":
    sys.exit(main())
