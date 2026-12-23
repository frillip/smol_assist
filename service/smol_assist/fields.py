"""Broadcast field tables: the integers the store keeps, their widths and scales.

Every ephemeris and parameter set is kept as the raw integers the satellite
broadcast, at the ICD's scale. The names are the JSON keys of the API.
Sources (RINEX gives physical values, RTCM gives the integers) are converted
into these, and every value is checked against its field's width: a value
that does not fit means a bad source, and the record is refused.

Widths and scales: IS-GPS-200N, Galileo OS SIS ICD 2.2, BDS-SIS-ICD-B1I-3.0,
GLONASS ICD 5.1 (via RTCM 10403.1 DF110-DF136).
"""

from __future__ import annotations

from dataclasses import dataclass

U, S, M = "u", "s", "m"     # unsigned, two's complement, sign-magnitude (GLONASS)


@dataclass(frozen=True)
class Field:
    bits: int
    kind: str           # U, S or M
    scale: float = 1.0  # LSB in the ICD's unit

    def fits(self, n: int) -> bool:
        if self.kind == U:
            return 0 <= n < (1 << self.bits)
        if self.kind == S:
            return -(1 << (self.bits - 1)) <= n < (1 << (self.bits - 1))
        return abs(n) < (1 << (self.bits - 1))   # sign-magnitude: no -0, symmetric


class FieldError(ValueError):
    """A value does not fit its broadcast field."""


def to_int(table: dict[str, Field], name: str, value: float) -> int:
    """A physical value (in the ICD's unit) as the broadcast integer."""
    field = table[name]
    n = int(round(value / field.scale))
    if not field.fits(n):
        raise FieldError(f"{name} = {value!r} does not fit {field.bits} bits ({field.kind}) at {field.scale}")
    return n


def check(table: dict[str, Field], fields: dict[str, int]) -> None:
    """Every integer present fits its field (RTCM values are checked the same way)."""
    for name, n in fields.items():
        field = table.get(name)
        if field is not None and n is not None and not field.fits(n):
            raise FieldError(f"{name} = {n} does not fit {field.bits} bits ({field.kind})")


P = 2.0   # for readability: P ** -31

# Keplerian orbit and clock, shared shape (GPS, QZSS, Galileo; BeiDou differs below).
_KEPLER = {
    "crs": Field(16, S, P ** -5), "crc": Field(16, S, P ** -5),
    "delta_n": Field(16, S, P ** -43),
    "m0": Field(32, S, P ** -31), "omega0": Field(32, S, P ** -31),
    "i0": Field(32, S, P ** -31), "omega": Field(32, S, P ** -31),
    "cuc": Field(16, S, P ** -29), "cus": Field(16, S, P ** -29),
    "cic": Field(16, S, P ** -29), "cis": Field(16, S, P ** -29),
    "e": Field(32, U, P ** -33), "sqrt_a": Field(32, U, P ** -19),
    "omega_dot": Field(24, S, P ** -43), "idot": Field(14, S, P ** -43),
}

GPS_EPH = {   # also QZSS LNAV
    **_KEPLER,
    "week": Field(10, U), "ura": Field(4, U), "health": Field(6, U), "fit_interval": Field(1, U),
    "tgd": Field(8, S, P ** -31), "iodc": Field(10, U), "iode": Field(8, U),
    "toc": Field(16, U, 16), "toe": Field(16, U, 16),
    "af2": Field(8, S, P ** -55), "af1": Field(16, S, P ** -43), "af0": Field(22, S, P ** -31),
}

GAL_EPH = {   # I/NAV (and F/NAV's own fields, JSON only)
    **_KEPLER,
    "week": Field(12, U), "iod_nav": Field(10, U), "sisa": Field(8, U),
    "toc": Field(14, U, 60), "toe": Field(14, U, 60),
    "af2": Field(6, S, P ** -59), "af1": Field(21, S, P ** -46), "af0": Field(31, S, P ** -34),
    "bgd_e1e5a": Field(10, S, P ** -32), "bgd_e1e5b": Field(10, S, P ** -32),
    "e1b_hs": Field(2, U), "e1b_dvs": Field(1, U), "e5b_hs": Field(2, U), "e5b_dvs": Field(1, U),
    "e5a_hs": Field(2, U), "e5a_dvs": Field(1, U),
}

BDS_EPH = {
    "week": Field(13, U), "urai": Field(4, U), "sat_h1": Field(1, U),
    "aode": Field(5, U), "aodc": Field(5, U),
    "toc": Field(17, U, 8), "toe": Field(17, U, 8),
    "a2": Field(11, S, P ** -66), "a1": Field(22, S, P ** -50), "a0": Field(24, S, P ** -33),
    "tgd1": Field(10, S, 1e-10), "tgd2": Field(10, S, 1e-10),
    "crs": Field(18, S, P ** -6), "crc": Field(18, S, P ** -6),
    "cuc": Field(18, S, P ** -31), "cus": Field(18, S, P ** -31),
    "cic": Field(18, S, P ** -31), "cis": Field(18, S, P ** -31),
    "delta_n": Field(16, S, P ** -43),
    "m0": Field(32, S, P ** -31), "omega0": Field(32, S, P ** -31),
    "i0": Field(32, S, P ** -31), "omega": Field(32, S, P ** -31),
    "e": Field(32, U, P ** -33), "sqrt_a": Field(32, U, P ** -19),
    "omega_dot": Field(24, S, P ** -43), "idot": Field(14, S, P ** -43),
}

GLO_EPH = {   # state vector in PZ-90, km; sign-magnitude as broadcast
    "freq_channel": Field(6, S), "tb": Field(7, U), "tk": Field(12, U),
    "x": Field(27, M, P ** -11), "y": Field(27, M, P ** -11), "z": Field(27, M, P ** -11),
    "vx": Field(24, M, P ** -20), "vy": Field(24, M, P ** -20), "vz": Field(24, M, P ** -20),
    "ax": Field(5, M, P ** -30), "ay": Field(5, M, P ** -30), "az": Field(5, M, P ** -30),
    "gamma_n": Field(11, M, P ** -40), "tau_n": Field(22, M, P ** -30),
    "delta_tau_n": Field(5, M, P ** -30),
    "bn": Field(3, U), "en": Field(5, U), "ft": Field(4, U), "m": Field(2, U),
    "nt": Field(11, U), "n4": Field(5, U), "p1": Field(2, U), "ln": Field(1, U), "cn": Field(1, U),
}

# Parameter sets. Klobuchar coefficients are lists in the JSON (alpha, beta).
KLOBUCHAR_ALPHA = [Field(8, S, P ** -30), Field(8, S, P ** -27), Field(8, S, P ** -24), Field(8, S, P ** -24)]
KLOBUCHAR_BETA = [Field(8, S, P ** 11), Field(8, S, P ** 14), Field(8, S, P ** 16), Field(8, S, P ** 16)]

GPS_UTC = {   # also QZSS
    "a0": Field(32, S, P ** -30), "a1": Field(24, S, P ** -50), "tot": Field(8, U, 4096),
    "wnt": Field(8, U), "dt_ls": Field(8, S), "wn_lsf": Field(8, U), "dn": Field(8, U), "dt_lsf": Field(8, S),
}
GAL_UTC = {**GPS_UTC, "tot": Field(8, U, 3600)}
GAL_GGTO = {"a0g": Field(16, S, P ** -35), "a1g": Field(12, S, P ** -51),
            "t0g": Field(8, U, 3600), "wn0g": Field(6, U)}
GAL_IONO = {"ai0": Field(11, U, P ** -2), "ai1": Field(11, S, P ** -8), "ai2": Field(14, S, P ** -15)}
BDS_UTC = {"a0": Field(32, S, P ** -30), "a1": Field(24, S, P ** -50), "dt_ls": Field(8, S),
           "wn_lsf": Field(8, U), "dn": Field(8, U), "dt_lsf": Field(8, S), "wn_rec": Field(8, U)}
GLO_TIMEOFFSET = {"tau_c": Field(32, M, P ** -31), "tau_gps": Field(22, M, P ** -31),
                  "na": Field(11, U), "n4": Field(5, U)}

EPH_TABLES = {"gps": GPS_EPH, "qzss": GPS_EPH, "gal": GAL_EPH, "bds": BDS_EPH, "glo": GLO_EPH}

# How two deliveries of one record (same system, satellite, reference time and
# issue of data) are compared (store.Store._merge):
# COMPARE: the orbit and clock coefficients. Two RTCM streams carry the
#   transmitted integers, so they must agree exactly; a RINEX file's floats are
#   rounded back to integers, so against RINEX one LSB of difference is allowed.
# EXACT: discrete fields (reference times, issue counters, health, fit flag):
#   no rounding can explain a difference, so they must agree exactly, always.
# A disagreement in either makes the record DISPUTED: never served.
# ACCURACY: the accuracy index, which RINEX gives in metres and which writers
#   convert their own way: not a reason to dispute, so the worse (higher)
#   index of the two is kept, whichever arrived first.
# Fields one source lacks (RINEX has no GLONASS ft, nt, m; RTCM 1046 has no
# E5a health) are not compared, and are taken from the source that has them.
COMPARE = {
    "gps": ("af0", "af1", "af2", "tgd", "crs", "crc", "delta_n", "m0",
            "cuc", "cus", "cic", "cis", "e", "sqrt_a", "omega0", "i0", "omega", "omega_dot", "idot"),
    "gal": ("af0", "af1", "af2", "bgd_e1e5b", "crs", "crc", "delta_n", "m0",
            "cuc", "cus", "cic", "cis", "e", "sqrt_a", "omega0", "i0", "omega", "omega_dot", "idot"),
    "bds": ("a0", "a1", "a2", "tgd1", "crs", "crc", "delta_n", "m0",
            "cuc", "cus", "cic", "cis", "e", "sqrt_a", "omega0", "i0", "omega", "omega_dot", "idot"),
    "glo": ("x", "y", "z", "vx", "vy", "vz", "ax", "ay", "az", "gamma_n", "tau_n"),
}
COMPARE["qzss"] = COMPARE["gps"]
EXACT = {
    "gps": ("toe", "toc", "iode", "iodc", "health", "fit_interval"),
    "gal": ("toe", "toc", "iod_nav", "e1b_hs", "e1b_dvs", "e5b_hs", "e5b_dvs"),
    "bds": ("toe", "toc", "sat_h1"),          # AODE/AODC: writers fill them differently
    "glo": ("tb", "freq_channel", "bn"),
}
EXACT["qzss"] = EXACT["gps"]
ACCURACY = {"gps": "ura", "qzss": "ura", "gal": "sisa", "bds": "urai", "glo": "ft"}

# GPS URA and BeiDou URAI: index N covers accuracies up to these metres
# (IS-GPS-200 20.3.3.3.1.3; BDS 5.2.4.5 uses the same table).
URA_BOUNDS = (2.4, 3.4, 4.85, 6.85, 9.65, 13.65, 24.0, 48.0, 96.0, 192.0, 384.0, 768.0,
              1536.0, 3072.0, 6144.0)


def ura_index(metres: float) -> int:
    for index, bound in enumerate(URA_BOUNDS):
        if metres <= bound:
            return index
    return 15


def sisa_index(metres: float) -> int:
    """Galileo SISA index from metres (OS SIS ICD Table 89); 255 = no accuracy prediction."""
    if metres < 0:
        return 255
    if metres < 0.5:
        return int(round(metres * 100))
    if metres < 1.0:
        return 50 + int(round((metres - 0.5) / 0.02))
    if metres < 2.0:
        return 75 + int(round((metres - 1.0) / 0.04))
    if metres <= 6.0:
        return 100 + int(round((metres - 2.0) / 0.16))
    return 255
