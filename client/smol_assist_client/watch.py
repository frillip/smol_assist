#!/usr/bin/env python3
"""smol-assist-client watch: assist the receiver within seconds of it losing its fix.

    python -m smol_assist_client.watch [--config /etc/smol-assist/client.toml] [options]

Long-running, in place of the every-minute timer. It watches the receiver and,
once it has had no fix for HOLD_S (2) seconds, runs the client's usual check
(inject.run): NAV-STATUS, then the same decision as the timer's runs
(state.py: fetch once per receiver start-up, again when the set is due, 5
minutes after a failure), then the fetch and injection. While there is still
no fix it checks again every RECHECK_S seconds, so a set that comes due is
fetched as with the timer.

How it watches depends on [receiver] mode:
- gpsd: gpsd's TPV reports on a JSON connection of its own (mode 2 or 3 is a
  fix). Nothing is sent to the receiver while it has a fix; the check opens
  its own connection to gpsd, as the timer's runs do.
- serial: the device is held open the whole time (exclusively, as for one
  run), and NAV-STATUS is polled every POLL_S seconds. A drop in NAV-STATUS's
  time since start-up also counts as a reset.

The receiver's identity (MON-VER: which frames it takes) is asked once and
kept until gpsd or the device is lost, so a check after a reset costs one poll
(NAV-STATUS) before the fetch, not two.

gpsd or the device lost: it tries again with a growing pause, up to 30 s. It
exits only on a configuration error (2), or when stopped.
"""
from __future__ import annotations

import argparse
import json
import select
import socket
import sys
import time
from pathlib import Path

from . import config, inject
from .inject import debug, log
from .receiver import Receiver, ReceiverError
from .transport import DeviceTransport, TransportError

HOLD_S = 2.0          # no fix this long before checking: not for a moment's dropout. Short is
                      # safe: a dropout costs at most one fetch per receiver start-up (state.py)
RECHECK_S = 60.0      # still no fix: check again this often (the decision limits fetches)
POLL_S = 2.0          # serial: NAV-STATUS this often
SILENT_S = 30.0       # gpsd: no TPV from the device this long: say so (once)
BACKOFF_MAX_S = 30.0


class GpsdFix:
    """Fix or not, from gpsd's TPV reports for one device."""

    def __init__(self, host: str, port: int, device: str | None, timeout: float = 10.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.setblocking(False)
        self.buf = b""
        self.device = device
        self.sock.sendall(b'?WATCH={"enable":true,"json":true}\n')

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def discard(self) -> None:
        """Drop the reports that queued up while we were busy: they describe a moment
        that has passed (during an injection the fix can come and go several times)."""
        self.buf = b""
        while True:
            ready, _, _ = select.select([self.sock], [], [], 0)
            if not ready:
                return
            try:
                if not self.sock.recv(65536):
                    raise TransportError("gpsd closed the connection")
            except BlockingIOError:
                return

    def next(self, timeout: float) -> bool | None:
        """The fix state from the next TPV of our device within `timeout`, else None."""
        deadline = time.monotonic() + timeout
        while True:
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("class") == "TPV":
                    dev = obj.get("device")
                    if self.device is None and dev:
                        self.device = dev            # gpsd with one device: that one
                    if dev in (None, self.device):
                        return (obj.get("mode") or 0) >= 2
                elif obj.get("class") == "ERROR":
                    raise TransportError(f"gpsd: {obj.get('message')}")
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            ready, _, _ = select.select([self.sock], [], [], left)
            if not ready:
                return None
            try:
                chunk = self.sock.recv(65536)
            except BlockingIOError:
                continue
            if not chunk:
                raise TransportError("gpsd closed the connection")
            self.buf += chunk
            if len(self.buf) > 1 << 20:
                self.buf = self.buf[-65536:]


class SerialFix:
    """Fix or not, from NAV-STATUS polled on the device held open."""

    def __init__(self, s: config.Settings):
        self.transport = DeviceTransport(s.device, s.baud)
        self.rx = Receiver(self.transport, log)
        self.msss: int | None = None
        self.next_poll = 0.0

    def close(self) -> None:
        self.transport.close()

    def next(self, timeout: float) -> bool | None:
        wait = self.next_poll - time.monotonic()
        if wait > timeout:
            time.sleep(timeout)
            return None
        if wait > 0:
            time.sleep(wait)
        self.next_poll = time.monotonic() + POLL_S
        self.rx.drain()
        has_fix, _, msss = self.rx.fix()
        reset = self.msss is not None and msss + 2000 < self.msss
        self.msss = msss
        if reset:
            log("the receiver restarted")
            return False
        return has_fix


class Watcher:
    def __init__(self, s: config.Settings, state_path: Path | None, sleep=time.sleep, clock=time.monotonic):
        self.s, self.state_path = s, state_path
        self.sleep, self.clock = sleep, clock
        self.source = None
        self.fix: bool | None = None          # None: not known yet
        self.no_fix_since: float | None = None
        self.last_check: float | None = None
        self.last_report: float | None = None
        self.silent_said = False
        self.checks = 0                       # for tests
        self.loss_said = False                # the lost fix has been reported at notice
        self.known: dict = {}                 # the receiver's identity, kept between checks

    def _open(self):
        if self.s.mode == "serial":
            return SerialFix(self.s)
        host, _, port = self.s.gpsd.rpartition(":")
        return GpsdFix(host, int(port), self.s.device)

    def _observe(self, fix: bool, now: float) -> None:
        self.last_report = now
        self.silent_said = False
        # A fix gone for less than HOLD_S is a dropout (gpsd reports one now and then for a
        # receiver that keeps its fix): debug only. The journal hears of a loss once it has
        # lasted HOLD_S, as the check starts, and of the fix coming back after that.
        if fix and self.fix is not True:
            if self.loss_said or self.fix is None:
                log("the receiver has a fix")
            elif self.no_fix_since is not None:
                debug(f"the fix is back after {now - self.no_fix_since:.1f} s")
            self.no_fix_since = None
            self.last_check = None
            self.loss_said = False
        elif not fix and self.fix is not False:
            debug(f"the receiver has no fix: checking in {HOLD_S:.0f} s if it has none then")
            self.no_fix_since = now
        self.fix = fix

    def _due(self, now: float) -> bool:
        if self.fix is not False or self.no_fix_since is None:
            return False
        if now - self.no_fix_since < HOLD_S:
            return False
        return self.last_check is None or now - self.last_check >= RECHECK_S

    def _check(self, now: float) -> None:
        if not self.loss_said:
            log(f"the receiver has had no fix for {now - self.no_fix_since:.0f} s: checking it")
            self.loss_said = True
        self.last_check = now
        self.checks += 1
        rx = self.source.rx if isinstance(self.source, SerialFix) else None
        code = inject.run(self.s, state_path=self.state_path, rx=rx, known=self.known)
        if code == 4:
            self.known.clear()                # the receiver may have changed: ask again next time
        if isinstance(self.source, GpsdFix):
            self.source.discard()
        if code not in (0,):
            log(f"check ended with status {code}; again in {RECHECK_S:.0f} s if still no fix")

    def step(self, timeout: float = 1.0) -> None:
        """One read of the source (opened if needed) and, if due, one check."""
        if self.source is None:
            self.source = self._open()
            self.fix, self.no_fix_since, self.last_check = None, None, None
            self.last_report = self.clock()
            debug("watching")
        fix = self.source.next(timeout)
        now = self.clock()
        if fix is not None:
            self._observe(fix, now)
        elif not self.silent_said and self.last_report is not None and now - self.last_report > SILENT_S:
            log(f"nothing from the receiver for {SILENT_S:.0f} s")
            self.silent_said = True
        if self._due(now):
            self._check(now)

    def close(self) -> None:
        self.known.clear()
        if self.source is not None:
            self.source.close()
            self.source = None

    def run_forever(self) -> None:
        pause = 1.0
        said = False
        while True:
            try:
                self.step()
                if said:
                    log("watching again")
                pause, said = 1.0, False
            except (TransportError, ReceiverError, OSError) as exc:
                self.close()
                if not said:
                    log(f"lost the receiver ({exc}); trying again, up to every {BACKOFF_MAX_S:.0f} s")
                    said = True
                self.sleep(pause)
                pause = min(pause * 2, BACKOFF_MAX_S)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="smol-assist-client-watch", description=__doc__.splitlines()[1],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    config.add_arguments(p)
    p.add_argument("--state", type=Path, metavar="FILE",
                   help="remember fetches here (the unit passes one; as the timer's runs)")
    args = p.parse_args(argv)
    try:
        s = config.from_arguments(args)
    except config.ConfigError as exc:
        log(f"configuration: {exc}")
        return 2
    target = s.gpsd + (f" {s.device}" if s.device else "") if s.mode == "gpsd" else s.device
    log(f"watching the receiver ({s.mode} {target}); settings: {s.describe()}")
    w = Watcher(s, args.state)
    try:
        w.run_forever()
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        import traceback
        log(f"stopped by an error: {exc!r}\n" + traceback.format_exc().rstrip(), level=inject.ERR)
        return 1
    finally:
        w.close()


if __name__ == "__main__":
    sys.exit(main())
