"""Talking UBX to a u-blox receiver over a transport: polls, configuration, and
assistance frames paced by MGA-ACK.

Message layouts from the u-blox M9 SPG 4.04 interface description
(UBX-21022436 R02); the same in the ZED-F9T and F10 descriptions for what is
used here: MON-VER, NAV-STATUS, CFG-VALGET/VALSET, ACK-ACK/NAK, MGA-ACK.
"""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field
from typing import Callable

from smol_assist import ubx_mga

CLS_NAV, CLS_ACK, CLS_CFG, CLS_MON, CLS_MGA = 0x01, 0x05, 0x06, 0x0A, 0x13
ID_NAV_STATUS, ID_MON_VER, ID_VALGET, ID_VALSET, ID_RST, ID_MGA_ACK = 0x03, 0x04, 0x8B, 0x8A, 0x04, 0x60
KEY_ACKAIDING = 0x10110025          # CFG-NAVSPG-ACKAIDING, type L (1 byte)
INFO = {0: "accepted", 1: "receiver does not know the time", 2: "message version not supported",
        3: "size does not match version", 4: "could not be stored", 5: "receiver not ready",
        6: "unknown message type"}


class ReceiverError(RuntimeError):
    pass


@dataclass
class Identity:
    module: str             # e.g. ZED-F9T, NEO-M9N
    firmware: str           # e.g. TIM 2.20
    protocol: str           # e.g. 29.20
    gnss: str               # e.g. GPS;GLO;GAL;BDS
    software: str

    @property
    def family(self) -> str:
        """What decides which frames it takes: M9, F9 or F10."""
        m = self.module.upper()
        if "F10" in m:
            return "F10"
        if "M9" in m:
            return "M9"
        if "F9" in m:
            return "F9"
        return "unknown"

    def takes(self, gnss: str, sv: int | None, kind: str) -> bool:
        if gnss == "glo" and self.family == "F10":
            return False                                     # F10 has no MGA-GLO messages
        if gnss == "bds" and kind == "ephemeris" and sv is not None and sv > ubx_mga.BDS_SVID_LIMIT_M9_F10:
            return self.family not in ("M9", "F10")
        return True


@dataclass
class SendReport:
    sent: int = 0
    accepted: int = 0
    refused: list[tuple[str, int, str]] = field(default_factory=list)   # (what, infoCode, meaning)
    unacknowledged: list[str] = field(default_factory=list)
    timings: list[tuple[str, int, float]] = field(default_factory=list)  # (what, writes, s to its ACK)
    taken: list[str] = field(default_factory=list)                       # what was accepted
    stopped: str | None = None    # why the rest was not sent (inject: the time not taken)


class Receiver:
    def __init__(self, transport, log=None):
        self.t = transport
        self.buffer = b""
        self.frames: list[tuple[int, int, bytes]] = []
        self.log = log or (lambda *a: None)

    # --- frames in --------------------------------------------------------------------------

    def _collect(self, timeout: float) -> None:
        self.buffer += self.t.read(timeout)
        while True:
            i = self.buffer.find(ubx_mga.SYNC)
            if i < 0:
                self.buffer = self.buffer[-1:]               # keep a lone 0xB5
                return
            if len(self.buffer) < i + 6:
                self.buffer = self.buffer[i:]
                return
            cls, msg_id, length = struct.unpack_from("<BBH", self.buffer, i + 2)
            end = i + 8 + length
            if length > 4096:                                # not a frame: a stray B5 62
                self.buffer = self.buffer[i + 2:]
                continue
            if len(self.buffer) < end:
                self.buffer = self.buffer[i:]
                return
            body = self.buffer[i + 2:i + 6 + length]
            if ubx_mga.checksum(body) == self.buffer[end - 2:end]:
                self.frames.append((cls, msg_id, self.buffer[i + 6:end - 2]))
                self.buffer = self.buffer[end:]
            else:
                self.buffer = self.buffer[i + 2:]

    def wait(self, cls: int, msg_id: int, timeout: float, match=None) -> bytes | None:
        """The payload of the next frame of this class and ID (and matching), or None."""
        deadline = time.monotonic() + timeout
        while True:
            for n, (c, i, payload) in enumerate(self.frames):
                if c == cls and i == msg_id and (match is None or match(payload)):
                    del self.frames[:n + 1]
                    return payload
            if len(self.frames) > 500:
                del self.frames[:-100]
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self._collect(min(left, 0.25))

    def drain(self) -> None:
        self._collect(0)
        self.frames.clear()

    # --- polls --------------------------------------------------------------------------------

    def poll(self, cls: int, msg_id: int, payload: bytes = b"", timeout: float = 3.0, tries: int = 3) -> bytes:
        for _ in range(tries):
            self.t.send(ubx_mga.frame(msg_id, payload, cls=cls))
            got = self.wait(cls, msg_id, timeout)
            if got is not None:
                return got
        raise ReceiverError(f"no answer to UBX 0x{cls:02x} 0x{msg_id:02x}")

    def identity(self) -> Identity:
        p = self.poll(CLS_MON, ID_MON_VER)
        text = lambda b: b.split(b"\0", 1)[0].decode("ascii", "replace").strip()
        ext = [text(p[i:i + 30]) for i in range(40, len(p), 30)]
        get = lambda key: next((e.split("=", 1)[1] for e in ext if e.startswith(key + "=")), "")
        gnss = next((e for e in ext if ";" in e and "=" not in e), "")
        return Identity(get("MOD"), get("FWVER"), get("PROTVER"), gnss, text(p[:30]))

    def fix(self) -> tuple[bool, int, int]:
        """(gpsFixOk, ttff ms, ms since start-up) from NAV-STATUS."""
        p = self.poll(CLS_NAV, ID_NAV_STATUS)
        _, gps_fix, flags = struct.unpack_from("<IBB", p, 0)
        ttff, msss = struct.unpack_from("<II", p, 8)
        return bool(flags & 1) and gps_fix >= 2, ttff, msss

    # --- configuration (RAM layer only: nothing here survives a power cycle) -----------------

    def get_ackaiding(self) -> int:
        p = self.poll(CLS_CFG, ID_VALGET, struct.pack("<BBHI", 0, 0, 0, KEY_ACKAIDING))
        if len(p) < 9 or struct.unpack_from("<I", p, 4)[0] != KEY_ACKAIDING:
            raise ReceiverError("CFG-VALGET: unexpected answer")
        return p[8]

    def set_ackaiding(self, value: int) -> None:
        payload = struct.pack("<BBBBIB", 0, 0x01, 0, 0, KEY_ACKAIDING, value)
        self.t.send(ubx_mga.frame(ID_VALSET, payload, cls=CLS_CFG))
        for _ in range(20):
            ack = self.wait(CLS_ACK, 0x01, 0.25, lambda p: p[:2] == bytes((CLS_CFG, ID_VALSET)))
            if ack is not None:
                return
            nak = self.wait(CLS_ACK, 0x00, 0.0, lambda p: p[:2] == bytes((CLS_CFG, ID_VALSET)))
            if nak is not None:
                raise ReceiverError("CFG-VALSET CFG-NAVSPG-ACKAIDING refused (NAK)")
        raise ReceiverError("CFG-VALSET: no ACK")

    # --- assistance ----------------------------------------------------------------------------

    def send_assistance(self, frames: list[tuple[str, bytes | Callable[[], bytes]]],
                        ack_timeout: float = 1.5, retries: int = 1, window: int = 1) -> SendReport:
        """Send the frames, each answered by its MGA-ACK, with at most `window` written and
        not yet answered (1: stop and wait, u-blox's advice, so the receiver's input buffer
        never overflows). An ACK is matched to its frame by message ID and the first four
        payload bytes (type, version, svId), which differ between the frames of one set.
        A frame unanswered after ack_timeout is written again, up to `retries` times.
        frames: (description, frame), or (description, a function that builds the frame)
        for one that must be built at the moment it is written: MGA-INI-TIME_UTC, whose
        time is applied on receipt, so a copy written again later would be stale (TRUST).
        The report times each frame from its last write to its ACK. Refusals are
        reported, never acted on here: what follows from them is the caller's."""
        report = SendReport()
        pending: dict[tuple[int, bytes], list] = {}     # key -> [what, frame, written, writes]
        nxt = 0
        while nxt < len(frames) or pending:
            while nxt < len(frames) and len(pending) < max(1, window):
                what, source = frames[nxt]
                nxt += 1
                frame = source() if callable(source) else source
                self.t.send(frame)
                report.sent += 1
                pending[(frame[3], bytes(frame[6:10]))] = [what, source, time.monotonic(), 1]
            soonest = min(p[2] for p in pending.values()) + ack_timeout
            self._collect(max(0.0, min(0.25, soonest - time.monotonic())))
            now = time.monotonic()
            kept = []
            for cls, msg_id, payload in self.frames:
                key = (payload[3], bytes(payload[4:8])) if (cls, msg_id) == (CLS_MGA, ID_MGA_ACK) \
                    and len(payload) >= 8 else None
                if key is None:
                    kept.append((cls, msg_id, payload))
                    continue
                entry = pending.pop(key, None)
                if entry is None:
                    continue                                   # a late ACK of a frame written twice
                what = entry[0]
                report.timings.append((what, entry[3], now - entry[2]))
                if payload[0] == 1:
                    report.accepted += 1
                    report.taken.append(what)
                else:
                    report.refused.append((what, payload[2], INFO.get(payload[2], "?")))
            self.frames = kept[-100:]
            for key, entry in list(pending.items()):
                if now - entry[2] < ack_timeout:
                    continue
                if entry[3] <= retries:
                    self.t.send(entry[1]() if callable(entry[1]) else entry[1])
                    report.sent += 1
                    entry[2], entry[3] = now, entry[3] + 1
                else:
                    del pending[key]
                    report.unacknowledged.append(entry[0])
                    self.log(f"{entry[0]}: no MGA-ACK")
        return report

    RESET_MASK = {"cold": 0xFFFF, "warm": 0x0001, "hot": 0x0000}   # navBbrMask: what is cleared

    def reset(self, kind: str = "cold") -> None:
        """CFG-RST, GNSS only (resetMode 0x02, which keeps the configuration in RAM).
        cold: all navigation data cleared, almanac included; warm: ephemerides only;
        hot: nothing. Never acknowledged."""
        self.t.send(ubx_mga.frame(ID_RST, struct.pack("<HBB", self.RESET_MASK[kind], 0x02, 0), cls=CLS_CFG))

    def cold_reset(self) -> None:
        self.reset("cold")
