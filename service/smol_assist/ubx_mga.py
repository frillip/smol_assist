"""UBX-MGA assistance frames from the store's broadcast integers.

One encoder for everyone: the server uses it for content=ubx and
format=ubx; the reference Linux client imports it to build its frames from
content=fields. Layouts are the u-blox M9 SPG 4.04 interface description
(UBX-21022436 R02, §3.13), identical in the ZED-F9T (UBX-20033631) and F10 SPG
6.00 (UBX-23002975) descriptions except that F10 has no MGA-GLO messages and
M9/F10 take MGA-BDS-EPH only for svId 1-37.

The store holds each field as the broadcast integer at its ICD scale, and the
MGA field has the same scale in every case but one (GLONASS tauC, below), so
encoding is packing: little-endian, at the documented offset. GLONASS values
are sign-magnitude on air but stored as plain signed integers, so they pack as
two's complement like the rest. Anything that does not fit its MGA field, or a
field the record lacks, raises EncodeError: no frame is better than a guessed
one.

    frame = ubx_mga.ephemeris("gps", 5, fields)
    frame = ubx_mga.parameters("gps", "utc", fields)       # None: no MGA message for it
    frames = ubx_mga.time_utc(unix_time, accuracy_s, leap) + ubx_mga.pos_llh(lat, lon, alt_m, acc_m)
"""

from __future__ import annotations

import struct
import time
from typing import Any, Iterator, Mapping

SYNC = b"\xb5\x62"
CLASS_MGA = 0x13
MSG_ID = {"gps": 0x00, "gal": 0x02, "bds": 0x03, "qzss": 0x05, "glo": 0x06, "ini": 0x40, "ack": 0x60}
BDS_SVID_LIMIT_M9_F10 = 37      # MGA-BDS-EPH on M9 and F10 takes svId 1..37

# Layouts: (message type byte, payload length, [(offset, struct code, field)]).
# Bytes not listed are reserved and stay zero; byte 1 is the version, 0.
_GPS_EPH = (0x01, 68, [
    (2, "B", "sv"), (4, "B", "fit_interval"), (5, "B", "ura"), (6, "B", "health"), (7, "b", "tgd"),
    (8, "H", "iodc"), (10, "H", "toc"), (13, "b", "af2"), (14, "h", "af1"), (16, "i", "af0"),
    (20, "h", "crs"), (22, "h", "delta_n"), (24, "i", "m0"), (28, "h", "cuc"), (30, "h", "cus"),
    (32, "I", "e"), (36, "I", "sqrt_a"), (40, "H", "toe"), (42, "h", "cic"), (44, "i", "omega0"),
    (48, "h", "cis"), (50, "h", "crc"), (52, "i", "i0"), (56, "i", "omega"), (60, "i", "omega_dot"),
    (64, "h", "idot"),
])
_GAL_EPH = (0x01, 76, [
    (2, "B", "sv"), (4, "H", "iod_nav"), (6, "h", "delta_n"), (8, "i", "m0"), (12, "I", "e"),
    (16, "I", "sqrt_a"), (20, "i", "omega0"), (24, "i", "i0"), (28, "i", "omega"), (32, "i", "omega_dot"),
    (36, "h", "idot"), (38, "h", "cuc"), (40, "h", "cus"), (42, "h", "crc"), (44, "h", "crs"),
    (46, "h", "cic"), (48, "h", "cis"), (50, "H", "toe"), (52, "i", "af0"), (56, "i", "af1"),
    (60, "b", "af2"), (61, "B", "sisa"), (62, "H", "toc"), (64, "h", "bgd_e1e5b"),
    (68, "B", "e1b_hs"), (69, "B", "e1b_dvs"), (70, "B", "e5b_hs"), (71, "B", "e5b_dvs"),
])
_BDS_EPH = (0x01, 88, [
    (2, "B", "sv"), (4, "B", "sat_h1"), (5, "B", "aodc"), (6, "h", "a2"), (8, "i", "a1"), (12, "i", "a0"),
    (16, "I", "toc"), (20, "h", "tgd1"), (22, "B", "urai"), (23, "B", "aode"), (24, "I", "toe"),
    (28, "I", "sqrt_a"), (32, "I", "e"), (36, "i", "omega"), (40, "h", "delta_n"), (42, "h", "idot"),
    (44, "i", "m0"), (48, "i", "omega0"), (52, "i", "omega_dot"), (56, "i", "i0"), (60, "i", "cuc"),
    (64, "i", "cus"), (68, "i", "crc"), (72, "i", "crs"), (76, "i", "cic"), (80, "i", "cis"),
])
_GLO_EPH = (0x01, 48, [
    (2, "B", "sv"), (4, "B", "ft"), (5, "B", "B"), (6, "B", "m"), (7, "b", "freq_channel"),
    (8, "i", "x"), (12, "i", "y"), (16, "i", "z"), (20, "i", "vx"), (24, "i", "vy"), (28, "i", "vz"),
    (32, "b", "ax"), (33, "b", "ay"), (34, "b", "az"), (35, "B", "tb"), (36, "h", "gamma_n"),
    (38, "B", "en"), (39, "b", "delta_tau_n"), (40, "i", "tau_n"),
])
_KLOBUCHAR = (0x06, 16, [(4 + i, "b", f"alpha{i}") for i in range(4)] + [(8 + i, "b", f"beta{i}") for i in range(4)])
_GPS_UTC = (0x05, 20, [
    (4, "i", "a0"), (8, "i", "a1"), (12, "b", "dt_ls"), (13, "B", "tot"), (14, "B", "wnt"),
    (15, "B", "wn_lsf"), (16, "B", "dn"), (17, "b", "dt_lsf"),
])
_BDS_UTC = (0x05, 20, [
    (4, "i", "a0"), (8, "i", "a1"), (12, "b", "dt_ls"), (14, "B", "wn_rec"), (15, "B", "wn_lsf"),
    (16, "B", "dn"), (17, "b", "dt_lsf"),
])
_GAL_TIMEOFFSET = (0x03, 12, [(4, "h", "a0g"), (6, "h", "a1g"), (8, "B", "t0g"), (9, "B", "wn0g")])
_GLO_TIMEOFFSET = (0x03, 20, [(2, "H", "na"), (4, "i", "tau_c27"), (8, "i", "tau_gps"),
                              (12, "h", "b1"), (14, "h", "b2")])

EPHEMERIS = {"gps": _GPS_EPH, "qzss": _GPS_EPH, "gal": _GAL_EPH, "bds": _BDS_EPH, "glo": _GLO_EPH}
PARAMETERS = {
    ("gps", "iono"): _KLOBUCHAR, ("gps", "utc"): _GPS_UTC,
    ("gal", "utc"): _GPS_UTC, ("gal", "time_offset"): _GAL_TIMEOFFSET,
    ("bds", "iono"): _KLOBUCHAR, ("bds", "utc"): _BDS_UTC,
    ("glo", "time_offset"): _GLO_TIMEOFFSET,
}
_SYSTEM_OF_ID = {MSG_ID[s]: s for s in ("gps", "gal", "bds", "qzss", "glo")}
# No MGA message: QZSS UTC and iono, Galileo iono (NeQuick). JSON only.


class EncodeError(ValueError):
    pass


def checksum(body: bytes) -> bytes:
    """UBX 8-bit Fletcher over class, ID, length and payload."""
    a = b = 0
    for byte in body:
        a = (a + byte) & 0xFF
        b = (b + a) & 0xFF
    return bytes((a, b))


def frame(msg_id: int, payload: bytes, cls: int = CLASS_MGA) -> bytes:
    body = struct.pack("<BBH", cls, msg_id, len(payload)) + payload
    return SYNC + body + checksum(body)


def _pack(layout, values: Mapping[str, Any], what: str) -> bytes:
    type_byte, length, fields = layout
    payload = bytearray(length)
    payload[0] = type_byte
    for offset, code, name in fields:
        value = values.get(name)
        if value is None:
            raise EncodeError(f"{what}: no {name}")
        try:
            struct.pack_into("<" + code, payload, offset, value)
        except struct.error as exc:
            raise EncodeError(f"{what}: {name} {value} does not fit {code}") from exc
    return bytes(payload)


def ephemeris(system: str, sv: int, fields: Mapping[str, Any]) -> bytes:
    """The MGA-*-EPH frame for one record."""
    layout = EPHEMERIS.get(system)
    if layout is None:
        raise EncodeError(f"no MGA ephemeris message for {system}")
    values = {**fields, "sv": sv}
    if system == "glo":
        # B: the health word. RTCM carries only its MSB (stored as 0 or 4); l_n = 1
        # (the satellite's own unhealthy flag) is shown to the receiver the same way.
        bn = fields.get("bn")
        values["B"] = None if bn is None else bn | (4 if fields.get("ln") else 0)
    return frame(MSG_ID[system], _pack(layout, values, f"{system} {sv} ephemeris"))


def _round_shift(value: int, bits: int) -> int:
    """value / 2**bits, rounded half away from zero."""
    half = 1 << (bits - 1)
    return (abs(value) + half) >> bits if value >= 0 else -((abs(value) + half) >> bits)


def parameters(system: str, kind: str, fields: Mapping[str, Any]) -> bytes | None:
    """The MGA frame for a parameter set, or None if u-blox has no message for it.

    Raises EncodeError if the set cannot be sent as broadcast: a UTC set without
    its leap announcement (Store.param leaves those null rather than guess), or a
    Galileo GGTO set marked not valid (all ones)."""
    layout = PARAMETERS.get((system, kind))
    if layout is None:
        return None
    values = dict(fields)
    if kind == "iono":
        values.update({f"alpha{i}": v for i, v in enumerate(fields["alpha"])})
        values.update({f"beta{i}": v for i, v in enumerate(fields["beta"])})
    if system == "gal" and kind == "time_offset":
        if (fields.get("a0g"), fields.get("a1g"), fields.get("t0g"), fields.get("wn0g")) == (-1, -1, 255, 63):
            raise EncodeError("gal time_offset: GGTO marked not valid")
    if system == "glo":
        # MGA tauC is at 2^-27 s, GLONASS-M broadcasts 2^-31 s: lossy, 7.5 ns steps
        # (DF133 against the MGA layout). B1, B2 (UT1) are not in RTCM: zero.
        if fields.get("tau_c") is not None:
            values["tau_c27"] = _round_shift(fields["tau_c"], 4)
        values.setdefault("b1", 0)
        values.setdefault("b2", 0)
    return frame(MSG_ID[system], _pack(layout, values, f"{system} {kind}"))


def time_utc(unix_time: float, accuracy_s: float, leap: int | None = None) -> bytes:
    """MGA-INI-TIME_UTC, on receipt (no EXTINT pulse). Send it first: without time
    the receiver refuses the rest (MGA-ACK infoCode 1)."""
    seconds = int(unix_time // 1)
    ns = int(round((unix_time - seconds) * 1e9))
    if ns >= 1_000_000_000:
        seconds, ns = seconds + 1, ns - 1_000_000_000
    tm = time.gmtime(seconds)
    acc_s = int(accuracy_s // 1)
    acc_ns = int(round((accuracy_s - acc_s) * 1e9))
    payload = struct.pack("<BBBbHBBBBBBIHHI", 0x10, 0, 0, -128 if leap is None else leap,
                          tm.tm_year, tm.tm_mon, tm.tm_mday, tm.tm_hour, tm.tm_min, min(tm.tm_sec, 59), 0,
                          ns, min(acc_s, 0xFFFF), 0, min(acc_ns, 999_999_999))
    return frame(MSG_ID["ini"], payload)


def pos_llh(lat: float, lon: float, alt_m: float, accuracy_m: float) -> bytes:
    """MGA-INI-POS_LLH. accuracy_m: one standard deviation."""
    payload = struct.pack("<BBHiiiI", 0x01, 0, 0, int(round(lat * 1e7)), int(round(lon * 1e7)),
                          int(round(alt_m * 100)), int(round(accuracy_m * 100)))
    return frame(MSG_ID["ini"], payload)


# --- reading frames back (MGA-ACK, tests) -----------------------------------------------------

def frames_in(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    """(class, id, payload) of every whole, valid UBX frame in data."""
    i = 0
    while True:
        i = data.find(SYNC, i)
        if i < 0 or i + 8 > len(data):
            return
        cls, msg_id, length = struct.unpack_from("<BBH", data, i + 2)
        end = i + 6 + length + 2
        if end > len(data):
            return
        if checksum(data[i + 2:i + 6 + length]) == data[i + 6 + length:end]:
            yield cls, msg_id, data[i + 6:i + 6 + length]
            i = end
        else:
            i += 1


def ack(payload: bytes) -> dict[str, int]:
    """An MGA-ACK-DATA0 payload: accepted (type 1) or not, why, and which message."""
    kind, _, info, msg_id = payload[:4]
    return {"accepted": kind == 1, "info": info, "msg_id": msg_id, "start": payload[4:8]}


def decode(frame_bytes: bytes) -> tuple[str, str, dict[str, int]]:
    """(system, kind, fields) from an MGA frame this module makes: for tests and the tester."""
    found = list(frames_in(frame_bytes))
    if len(found) != 1:
        raise ValueError("not one UBX frame")
    cls, msg_id, payload = found[0]
    if cls != CLASS_MGA or msg_id not in _SYSTEM_OF_ID:
        raise ValueError(f"not an MGA assistance frame: 0x{cls:02x} 0x{msg_id:02x}")
    system = _SYSTEM_OF_ID[msg_id]
    type_byte = payload[0]
    if type_byte == 0x01:
        layout, kind = EPHEMERIS[system], "ephemeris"
    else:
        kind = {0x05: "utc", 0x06: "iono", 0x03: "time_offset"}[type_byte]
        layout = PARAMETERS[(system, kind)]
    if len(payload) != layout[1]:
        raise ValueError(f"{system} {kind}: length {len(payload)}, expected {layout[1]}")
    out = {name: struct.unpack_from("<" + code, payload, offset)[0] for offset, code, name in layout[2]}
    return system, kind, out
