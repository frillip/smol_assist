"""A simulated u-blox receiver, a simulated gpsd in front of it, and a stand-in for the
service, for host tests of the client. The receiver models what the client relies on:
MON-VER, NAV-STATUS, CFG-VALGET/VALSET of CFG-NAVSPG-ACKAIDING, CFG-RST, and MGA
frames acknowledged with MGA-ACK (refused with infoCode 1 until it knows the time)."""

from __future__ import annotations

import http.server
import json
import socket
import struct
import threading

from smol_assist import ubx_mga


class SimReceiver:
    def __init__(self, module="ZED-F9T", firmware="TIM 2.20", protocol="29.20", has_fix=False,
                 drop_acks_for=()):
        self.module, self.firmware, self.protocol = module, firmware, protocol
        self.has_fix = has_fix
        self.ackaiding = 0
        self.knows_time = False
        self.received: list[bytes] = []          # every whole frame written to it
        self.mga: list[bytes] = []               # MGA frames it took
        self.out = b""
        self.inbuf = b""
        self.resets = 0
        self.drop_acks_for = set(drop_acks_for)  # MGA msg IDs whose ACKs get "lost"

    def write(self, data: bytes) -> None:
        self.inbuf += data
        for cls, msg_id, payload in ubx_mga.frames_in(self.inbuf):
            self.received.append(ubx_mga.frame(msg_id, payload, cls=cls))
            self._handle(cls, msg_id, payload)
        self.inbuf = b""
        self.out += b"$GNGGA,,,,,,0,00,99.99,,,,,,*56\r\n"         # NMEA noise, as receivers send

    def _reply(self, cls, msg_id, payload):
        self.out += ubx_mga.frame(msg_id, payload, cls=cls)

    def _handle(self, cls, msg_id, payload):
        if (cls, msg_id) == (0x0A, 0x04):
            text = lambda s, n: s.encode().ljust(n, b"\0")
            ext = [f"FWVER={self.firmware}", f"PROTVER={self.protocol}", f"MOD={self.module}", "GPS;GLO;GAL;BDS"]
            self._reply(0x0A, 0x04, text("EXT CORE 1.00", 30) + text("00190000", 10)
                        + b"".join(text(e, 30) for e in ext))
        elif (cls, msg_id) == (0x01, 0x03):
            self._reply(0x01, 0x03, struct.pack("<IBBBBII", 0, 3 if self.has_fix else 0,
                                                1 if self.has_fix else 0, 0, 0, 30000, 60000))
        elif (cls, msg_id) == (0x06, 0x8B):
            key = struct.unpack_from("<I", payload, 4)[0]
            self._reply(0x06, 0x8B, struct.pack("<BBHIB", 1, 0, 0, key, self.ackaiding))
        elif (cls, msg_id) == (0x06, 0x8A):
            key, value = struct.unpack_from("<IB", payload, 4)
            if key == 0x10110025:
                self.ackaiding = value
            self._reply(0x05, 0x01, bytes((0x06, 0x8A)))
        elif (cls, msg_id) == (0x06, 0x04):
            self.resets += 1
            self.knows_time = False
            self.has_fix = False
        elif cls == 0x13:
            accepted = True
            info = 0
            if msg_id == 0x40 and payload[0] == 0x10:
                self.knows_time = True
            elif msg_id != 0x40 and not self.knows_time:
                accepted, info = False, 1
            if accepted:
                self.mga.append(ubx_mga.frame(msg_id, payload))
            if self.ackaiding and msg_id not in self.drop_acks_for:
                self._reply(0x13, 0x60, bytes((1 if accepted else 0, 0, info, msg_id)) + payload[:4])

    def take_output(self) -> bytes:
        out, self.out = self.out, b""
        return out


class SimTransport:
    """The client's transport interface, straight onto a SimReceiver."""

    def __init__(self, rx: SimReceiver):
        self.rx = rx

    def send(self, frame: bytes) -> None:
        self.rx.write(frame)

    def read(self, timeout: float) -> bytes:
        return self.rx.take_output()

    def close(self) -> None:
        pass


class SimGpsd:
    """Enough of gpsd's JSON protocol for the client: VERSION, ?WATCH raw=2 (DEVICES,
    WATCH, then the device's bytes verbatim), ?DEVICE hexdata (written to the device)."""

    def __init__(self, rx: SimReceiver, path="/dev/gnss0", max_line=4096):
        self.rx, self.path, self.max_line = rx, path, max_line
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.lines: list[str] = []
        threading.Thread(target=self._serve, daemon=True).start()

    @staticmethod
    def _send(conn, data: bytes) -> None:
        try:
            conn.sendall(data)
        except OSError:
            pass                      # the client has gone: as gpsd, carry on

    def _serve(self):
        conn, _ = self.server.accept()
        self._send(conn, b'{"class":"VERSION","release":"3.25","rev":"3.25","proto_major":3,"proto_minor":15}\r\n')
        buf = b""
        conn.settimeout(0.02)
        watching = False
        while True:
            try:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            except socket.timeout:
                pass
            except OSError:
                return
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode()
                self.lines.append(text)
                if text.startswith("?WATCH="):
                    watching = json.loads(text[7:]).get("enable", False)
                    self._send(conn, ('{"class":"DEVICES","devices":[{"class":"DEVICE","path":"%s",'
                                  '"driver":"u-blox"}]}\r\n' % self.path).encode())
                    self._send(conn, b'{"class":"WATCH","enable":true,"raw":2}\r\n')
                elif text.startswith("?DEVICE="):
                    if len(text) > self.max_line:
                        self._send(conn, b'{"class":"ERROR","message":"overlong command"}\r\n')
                        continue
                    args = json.loads(text[8:])
                    self.rx.write(bytes.fromhex(args["hexdata"]))
                    self._send(conn, ('{"class":"DEVICE","path":"%s"}\r\n' % self.path).encode())
            if watching:
                out = self.rx.take_output()
                if out:
                    self._send(conn, out)


class SimService:
    """/smol_assist/api/v1/assist answered by the service's own builder over a store."""

    def __init__(self, store, now_fn):
        from smol_assist import assist
        self.requests: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                import urllib.parse
                outer.requests.append(self.path)
                url = urllib.parse.urlparse(self.path)
                args = dict(urllib.parse.parse_qsl(url.query))
                try:
                    q = assist.parse_query(args)
                    body = json.dumps(assist.build(store, q, int(now_fn())), sort_keys=True).encode()
                    self.send_response(200)
                except assist.RequestError as exc:
                    body = json.dumps({"error": {"code": exc.code, "message": exc.message}}).encode()
                    self.send_response(exc.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
