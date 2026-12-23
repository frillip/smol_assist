"""RTCM 3 ephemeris messages from an NTRIP stream, to store records.

Framing: preamble 0xD3, 6 reserved bits, 10-bit length, payload, CRC-24Q.
Messages decoded: 1019 GPS, 1020 GLONASS, 1042 BeiDou, 1044 QZSS, 1045
Galileo F/NAV (counted, not stored: MGA-GAL-EPH carries I/NAV), 1046 Galileo
I/NAV. RTCM carries the broadcast integers at the ICD's scales, so a decoded
field is the store's integer as it stands.

WIRE: layouts 1019 and 1020 are from RTCM 10403.1 Tables 3.5-21 and 3.5-22.
Layouts 1042, 1044, 1045 and 1046 came in later revisions; they match, field
for field (order, width, signedness and scale), the RTCM 10403 definitions in
pyrtcm 1.2.4 (rtcmtypes_get.py, rtcmtypes_core.py), and so do 1019 and 1020.
DF below gives each field's RTCM data field number. tests/test_rtcm_pyrtcm.py
checks all of this, and decodes random, RINEX-derived and captured frames
with both decoders, whenever pyrtcm is installed.
"""

from __future__ import annotations

from . import gnsstime as gt
from .fields import EPH_TABLES, GLO_TIMEOFFSET, check
from .records import Ephemeris, Param

PREAMBLE = 0xD3
MAX_PAYLOAD = 1023


def _crc24q_table() -> list[int]:
    table = []
    for i in range(256):
        crc = i << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
        table.append(crc & 0xFFFFFF)
    return table


_CRC_TABLE = _crc24q_table()


def crc24q(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFF) ^ _CRC_TABLE[(crc >> 16) ^ byte]
    return crc


class Framer:
    """Splits a byte stream into RTCM 3 payloads, resynchronising after damage."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.crc_errors = 0

    def feed(self, data: bytes) -> list[bytes]:
        self.buffer += data
        frames = []
        buf = self.buffer
        while True:
            start = buf.find(PREAMBLE)
            if start < 0:
                buf.clear()
                break
            if start:
                del buf[:start]
            if len(buf) < 3:
                break
            if buf[1] & 0xFC:                      # reserved bits must be zero
                del buf[0]
                continue
            length = ((buf[1] & 0x03) << 8) | buf[2]
            total = 3 + length + 3
            if len(buf) < total:
                break
            body = bytes(buf[:3 + length])
            if crc24q(body) != int.from_bytes(buf[3 + length:total], "big"):
                self.crc_errors += 1
                del buf[0]                         # a false preamble: look further on
                continue
            frames.append(body[3:])
            del buf[:total]
        return frames


class Bits:
    def __init__(self, data: bytes) -> None:
        self.value = int.from_bytes(data, "big")
        self.size = len(data) * 8
        self.pos = 0

    def take(self, bits: int, kind: str = "u") -> int:
        if self.pos + bits > self.size:
            raise ValueError("message shorter than its layout")
        shift = self.size - self.pos - bits
        raw = (self.value >> shift) & ((1 << bits) - 1)
        self.pos += bits
        if kind == "s" and raw & (1 << (bits - 1)):
            return raw - (1 << bits)
        if kind == "m":                            # sign-magnitude (GLONASS)
            magnitude = raw & ((1 << (bits - 1)) - 1)
            return -magnitude if raw >> (bits - 1) else magnitude
        return raw


# Layouts: (name, bits, kind). Names starting with "_" are read and dropped.
_KEPLER_GPS_TAIL = [
    ("crs", 16, "s"), ("delta_n", 16, "s"), ("m0", 32, "s"), ("cuc", 16, "s"), ("e", 32, "u"),
    ("cus", 16, "s"), ("sqrt_a", 32, "u"), ("toe", 16, "u"), ("cic", 16, "s"), ("omega0", 32, "s"),
    ("cis", 16, "s"), ("i0", 32, "s"), ("crc", 16, "s"), ("omega", 32, "s"), ("omega_dot", 24, "s"),
]

LAYOUTS: dict[int, list[tuple[str, int, str]]] = {
    1019: [("sv", 6, "u"), ("week", 10, "u"), ("ura", 4, "u"), ("_code_l2", 2, "u"),
           ("idot", 14, "s"), ("iode", 8, "u"), ("toc", 16, "u"), ("af2", 8, "s"), ("af1", 16, "s"),
           ("af0", 22, "s"), ("iodc", 10, "u"), *_KEPLER_GPS_TAIL,
           ("tgd", 8, "s"), ("health", 6, "u"), ("_l2p", 1, "u"), ("fit_interval", 1, "u")],
    1020: [("sv", 6, "u"), ("_channel", 5, "u"), ("_cn", 1, "u"), ("_cn_valid", 1, "u"),
           ("p1", 2, "u"), ("tk", 12, "u"), ("_bn_msb", 1, "u"), ("_p2", 1, "u"), ("tb", 7, "u"),
           ("vx", 24, "m"), ("x", 27, "m"), ("ax", 5, "m"),
           ("vy", 24, "m"), ("y", 27, "m"), ("ay", 5, "m"),
           ("vz", 24, "m"), ("z", 27, "m"), ("az", 5, "m"),
           ("_p3", 1, "u"), ("gamma_n", 11, "m"), ("_p", 2, "u"), ("_ln3", 1, "u"),
           ("tau_n", 22, "m"), ("delta_tau_n", 5, "m"), ("en", 5, "u"), ("_p4", 1, "u"),
           ("ft", 4, "u"), ("nt", 11, "u"), ("m", 2, "u"), ("_extra", 1, "u"),
           ("_na", 11, "u"), ("_tau_c", 32, "m"), ("_n4", 5, "u"), ("_tau_gps", 22, "m"),
           ("_ln5", 1, "u")],
    1042: [("sv", 6, "u"), ("week", 13, "u"), ("urai", 4, "u"), ("idot", 14, "s"), ("aode", 5, "u"),
           ("toc", 17, "u"), ("a2", 11, "s"), ("a1", 22, "s"), ("a0", 24, "s"), ("aodc", 5, "u"),
           ("crs", 18, "s"), ("delta_n", 16, "s"), ("m0", 32, "s"), ("cuc", 18, "s"), ("e", 32, "u"),
           ("cus", 18, "s"), ("sqrt_a", 32, "u"), ("toe", 17, "u"), ("cic", 18, "s"),
           ("omega0", 32, "s"), ("cis", 18, "s"), ("i0", 32, "s"), ("crc", 18, "s"),
           ("omega", 32, "s"), ("omega_dot", 24, "s"), ("tgd1", 10, "s"), ("tgd2", 10, "s"),
           ("sat_h1", 1, "u")],
    1044: [("sv", 4, "u"), ("toc", 16, "u"), ("af2", 8, "s"), ("af1", 16, "s"), ("af0", 22, "s"),
           ("iode", 8, "u"), *_KEPLER_GPS_TAIL, ("idot", 14, "s"), ("_code_l2", 2, "u"),
           ("week", 10, "u"), ("ura", 4, "u"), ("health", 6, "u"), ("tgd", 8, "s"),
           ("iodc", 10, "u"), ("fit_interval", 1, "u")],
}
_GAL_COMMON = [("sv", 6, "u"), ("week", 12, "u"), ("iod_nav", 10, "u"), ("sisa", 8, "u"),
               ("idot", 14, "s"), ("toc", 14, "u"), ("af2", 6, "s"), ("af1", 21, "s"), ("af0", 31, "s"),
               ("crs", 16, "s"), ("delta_n", 16, "s"), ("m0", 32, "s"), ("cuc", 16, "s"), ("e", 32, "u"),
               ("cus", 16, "s"), ("sqrt_a", 32, "u"), ("toe", 14, "u"), ("cic", 16, "s"),
               ("omega0", 32, "s"), ("cis", 16, "s"), ("i0", 32, "s"), ("crc", 16, "s"),
               ("omega", 32, "s"), ("omega_dot", 24, "s"), ("bgd_e1e5a", 10, "s")]
LAYOUTS[1045] = _GAL_COMMON + [("e5a_hs", 2, "u"), ("e5a_dvs", 1, "u")]
LAYOUTS[1046] = _GAL_COMMON + [("bgd_e1e5b", 10, "s"), ("e5b_hs", 2, "u"), ("e5b_dvs", 1, "u"),
                               ("e1b_hs", 2, "u"), ("e1b_dvs", 1, "u")]

# RTCM data field numbers, one per LAYOUTS entry (DF002, the message number, comes first
# in every message; 1020 and 1045 end with 7 reserved bits, 1046 with 2).
_DF_KEPLER_GPS = list(range(86, 101))                     # DF086..DF100
_DF_GAL = [252, 289, 290, 291, 292, *range(293, 313)]     # SISA is DF286 in 1046
DF: dict[int, list[str]] = {n: [f"DF{d:03d}" for d in ds] for n, ds in {
    1019: [9, 76, 77, 78, 79, 71, 81, 82, 83, 84, 85, *_DF_KEPLER_GPS, 101, 102, 103, 137],
    1020: [38, 40, *range(104, 137)],
    1042: list(range(488, 516)),
    1044: list(range(429, 458)),
    1045: [*_DF_GAL, 314, 315],
    1046: [252, 289, 290, 286, *range(292, 314), 316, 317, 287, 288],
}.items()}
assert all(len(DF[n]) == len(LAYOUTS[n]) for n in LAYOUTS)

SYSTEM_OF = {1019: "gps", 1020: "glo", 1042: "bds", 1044: "qzss", 1045: "gal", 1046: "gal"}
STORED = {1019, 1020, 1042, 1044, 1046}


def message_type(payload: bytes) -> int:
    return int.from_bytes(payload[:2], "big") >> 4 if len(payload) >= 2 else 0


def decode_fields(payload: bytes) -> tuple[int, dict[str, int]]:
    bits = Bits(payload)
    number = bits.take(12)
    layout = LAYOUTS.get(number)
    if layout is None:
        return number, {}
    return number, {name: bits.take(width, kind) for name, width, kind in layout}


def _toe_instant(system: str, toe_seconds: float, now: int, leap: int) -> int:
    """toe as the UTC instant nearest now: RTCM weeks are truncated, toe is not."""
    if system == "bds":
        week, _ = gt.bdt_week_sow(now, leap)
        week_start = gt.bdt_to_unix(week, 0, leap)
    else:
        week, _ = gt.gpst_week_sow(now, leap)
        week_start = gt.gpst_to_unix(week, 0, leap)
    return gt.nearest_sow_instant(week_start, toe_seconds, now)


TOE_SCALE = {"gps": 16, "qzss": 16, "gal": 60, "bds": 8}
GLONASS_EPOCH_1996 = 820454400 - gt.GLONASS_UTC     # 1996-01-01 00:00 Moscow, as Unix UTC
WEEK_MODULUS = {"gps": 1024, "qzss": 1024, "gal": 4096, "bds": 8192}
MAX_REF_DISTANCE = gt.DAY    # a live record's reference time is hours from now, never days


def check_current(system: str, ref: int, fields: dict[str, int], now: int, leap: int) -> None:
    """Raise unless the record's own date fields agree with the reference time placed
    nearest now: a replayed or stale broadcast must not pass for a current one.

    The week a message carries is the week it was transmitted in, so at a week
    boundary it may be one more or one less than toe's own week."""
    if abs(ref - now) > MAX_REF_DISTANCE:
        raise ValueError(f"reference time {ref - now:+d} s from now")
    if system == "glo":
        nt = fields.get("nt", 0)
        if nt:                                       # NT: day within the four-year cycle, 1-1461
            day = (ref - GLONASS_EPOCH_1996) // gt.DAY % 1461 + 1
            if min((nt - day) % 1461, (day - nt) % 1461) > 1:
                raise ValueError(f"NT {nt} does not match tb's day {day}")
        return
    if system == "bds":
        week, sow = gt.bdt_week_sow(ref, leap)
    else:
        week, sow = gt.gpst_week_sow(ref, leap)
        if system == "gal":
            week -= gt.GST_WEEK_OFFSET
    modulus = WEEK_MODULUS[system]
    diff = (fields["week"] - week) % modulus
    if diff == 0 or (diff == 1 and sow >= 6 * gt.DAY) or (diff == modulus - 1 and sow < gt.DAY):
        return
    raise ValueError(f"week {fields['week']} does not match toe's week {week % modulus}")


def to_records(payload: bytes, source: str, now: int, leap: int) -> tuple[int, list]:
    """(message number, records): an Ephemeris, and for 1020 perhaps a time-offset Param."""
    number, raw = decode_fields(payload)
    if number not in STORED:
        return number, []
    system = SYSTEM_OF[number]
    fields = {k: v for k, v in raw.items() if not k.startswith("_")}
    sv = fields.pop("sv")
    out: list = []

    if system == "glo":
        fields["freq_channel"] = raw["_channel"] - 7
        fields["bn"] = raw["_bn_msb"] << 2            # RTCM carries only the MSB of Bn
        fields["ln"] = raw["_ln3"] | raw["_ln5"]
        if raw["_cn_valid"]:
            fields["cn"] = raw["_cn"]
        if raw["_extra"]:                             # DF131: the fifth-string data is present
            fields["n4"] = raw["_n4"]
            params = {"tau_c": raw["_tau_c"], "tau_gps": raw["_tau_gps"],
                      "na": raw["_na"], "n4": raw["_n4"]}
            check(GLO_TIMEOFFSET, params)
            if raw["_n4"] and raw["_na"]:
                day = GLONASS_EPOCH_1996 + ((raw["_n4"] - 1) * 1461 + raw["_na"] - 1) * gt.DAY
                out.append(Param("glo", "time_offset", params, day, day + 2 * gt.DAY, now, source, day))
        check(EPH_TABLES["glo"], fields)
        ref = gt.glonass_tb_to_unix(fields["tb"], now)
        check_current("glo", ref, fields, now, leap)
        out.insert(0, Ephemeris("glo", sv, ref, fields, now, source))
        return number, out

    check(EPH_TABLES[system], fields)
    ref = _toe_instant(system, fields["toe"] * TOE_SCALE[system], now, leap)
    check_current(system, ref, fields, now, leap)
    iod = fields.get("iode", fields.get("iod_nav"))
    out.append(Ephemeris(system, sv, ref, fields, now, source, iod=iod))
    return number, out


def encode(number: int, values: dict[str, int]) -> bytes:
    """A whole RTCM frame from field values (missing fields are zero). For tests and tools."""
    layout = LAYOUTS[number]
    acc, size = number, 12
    for name, width, kind in layout:
        v = values.get(name, 0)
        if kind == "s" and v < 0:
            v += 1 << width
        elif kind == "m" and v < 0:
            v = (1 << (width - 1)) | -v
        acc = (acc << width) | (v & ((1 << width) - 1))
        size += width
    pad = (-size) % 8
    return frame((acc << pad).to_bytes((size + pad) // 8, "big"))


def frame(payload: bytes) -> bytes:
    """A payload as a whole frame: preamble, length, payload, CRC."""
    head = bytes([PREAMBLE, (len(payload) >> 8) & 0x03, len(payload) & 0xFF]) + payload
    return head + crc24q(head).to_bytes(3, "big")

