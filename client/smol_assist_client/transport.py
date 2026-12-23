"""Ways to the receiver: through gpsd, or the device itself.

Both give the same two operations: send(frame) and read(timeout) -> bytes.
read returns whatever the receiver sent (UBX, NMEA, anything), for the
caller's frame parser; JSON from gpsd is filtered out.
"""

from __future__ import annotations

import json
import os
import select
import socket
import termios
import time
import tty


class TransportError(RuntimeError):
    pass


class GpsdTransport:
    """Through a running gpsd, as ubxtool does: frames go out with ?DEVICE hexdata,
    and the receiver's own output comes back verbatim with ?WATCH raw=2.

    gpsd must be allowed to write to the device (not started read-only, -b)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 2947, device: str | None = None,
                 timeout: float = 10.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.setblocking(False)
        self.pending = b""
        self.raw = b""
        self.json: list[dict] = []
        banner = self._json_until(lambda o: o.get("class") == "VERSION", timeout)
        self.gpsd_version = banner.get("release", "?")
        self._send_line('?WATCH={"enable":true,"raw":2}')
        devices = self._json_until(lambda o: o.get("class") == "DEVICES", timeout)
        paths = [d.get("path") for d in devices.get("devices", []) if d.get("path")]
        if device is None:
            if len(paths) != 1:
                raise TransportError(f"gpsd has {len(paths)} devices {paths}: name one with --device")
            device = paths[0]
        elif paths and device not in paths:
            raise TransportError(f"gpsd has no device {device} (it has {paths})")
        self.device = device

    def _send_line(self, line: str) -> None:
        self.sock.sendall(line.encode("ascii") + b"\n")

    def _pump(self, timeout: float) -> None:
        ready, _, _ = select.select([self.sock], [], [], max(timeout, 0))
        if not ready:
            return
        try:
            chunk = self.sock.recv(65536)
        except BlockingIOError:
            return
        if not chunk:
            raise TransportError("gpsd closed the connection")
        self._split(chunk)

    def _split(self, chunk: bytes) -> None:
        """gpsd interleaves its JSON objects (one per line, starting '{"class":') with the
        device's raw bytes. JSON goes to self.json, everything else to self.raw."""
        data = self.pending + chunk
        self.pending = b""
        while data:
            start = data.find(b'{"class":')
            if start < 0:
                keep = max(0, len(data) - 8)              # a marker may be split across reads
                self.raw += data[:keep]
                self.pending = data[keep:]
                return
            self.raw += data[:start]
            end = data.find(b"\r\n", start)
            if end < 0:
                self.pending = data[start:]
                return
            try:
                self.json.append(json.loads(data[start:end]))
            except ValueError:
                self.raw += data[start:end + 2]           # it was not gpsd's after all
            data = data[end + 2:]

    def _json_until(self, wanted, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            for i, obj in enumerate(self.json):
                if wanted(obj):
                    del self.json[:i + 1]
                    return obj
                if obj.get("class") == "ERROR":
                    del self.json[:i + 1]
                    raise TransportError(f"gpsd: {obj.get('message')}")
            left = deadline - time.monotonic()
            if left <= 0:
                raise TransportError("no answer from gpsd")
            self._pump(left)

    def send(self, frame: bytes) -> None:
        self._send_line('?DEVICE=' + json.dumps({"path": self.device, "hexdata": frame.hex()},
                                                separators=(",", ":")))

    def read(self, timeout: float) -> bytes:
        self._pump(timeout)
        out, self.raw = self.raw, b""
        for obj in self.json:
            if obj.get("class") == "ERROR":
                self.json.clear()
                raise TransportError(f"gpsd: {obj.get('message')}")
        self.json.clear()
        return out

    def close(self) -> None:
        try:
            self._send_line('?WATCH={"enable":false}')
        except OSError:
            pass
        self.sock.close()


class DeviceTransport:
    """The receiver's own device (a USB CDC port such as /dev/ttyACM0, or a UART), opened
    exclusively. Nothing else may have it open: stop gpsd and anything else using it first."""

    def __init__(self, path: str, baud: int | None = None):
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        self.path = path
        try:
            if os.isatty(self.fd):
                tty.setraw(self.fd)
                if baud:
                    attrs = termios.tcgetattr(self.fd)
                    speed = getattr(termios, f"B{baud}")
                    attrs[4] = attrs[5] = speed
                    termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
                termios.tcflush(self.fd, termios.TCIOFLUSH)
                import fcntl
                fcntl.ioctl(self.fd, termios.TIOCEXCL)        # refuse other openers while we run
        except (termios.error, OSError, AttributeError) as exc:
            os.close(self.fd)
            raise TransportError(f"{path}: {exc}") from exc

    def send(self, frame: bytes) -> None:
        view = memoryview(frame)
        deadline = time.monotonic() + 5
        while view:
            try:
                n = os.write(self.fd, view)
                view = view[n:]
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TransportError(f"{self.path}: write timed out")
                select.select([], [self.fd], [], 0.1)

    def read(self, timeout: float) -> bytes:
        ready, _, _ = select.select([self.fd], [], [], max(timeout, 0))
        if not ready:
            return b""
        try:
            return os.read(self.fd, 65536)
        except BlockingIOError:
            return b""

    def close(self) -> None:
        os.close(self.fd)
