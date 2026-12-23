"""What the store holds: ephemerides and parameter sets, each with its validity window.

The windows come from each system's interface documents, and were measured
(2026-12-20, a 10 m worst-case rule) where no document gives one. They are computed here, once, from each record's own reference time, so
neither the decoders nor the clients need to know them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

HOUR = 3600

SYSTEMS = ("gps", "gal", "bds", "qzss", "glo")
BDS_GEO = frozenset({1, 2, 3, 4, 5, 59, 60, 61, 62, 63})   # D2 satellites: the GEO transform applies
GAL_ECCENTRIC = frozenset({14, 18})                           # e = 0.17: their extrapolation degrades fast


@dataclass
class Ephemeris:
    system: str                 # gps, gal, bds, qzss, glo
    sv: int                     # the constellation's own number (GLONASS slot)
    ref: int                    # UTC instant of toe (GLONASS: tb), Unix seconds
    fields: dict[str, int]      # broadcast integers, fields.py names
    received: int               # when the server got it
    source: str                 # "ntrip:<mountpoint>" or "rinex:<file>"
    iod: int | None = None      # issue of data where the system has one that pairs records

    @property
    def key(self) -> tuple:
        """Two records with the same key are the same broadcast, wherever they came from."""
        return (self.system, self.sv, self.ref, self.iod)

    def window(self) -> tuple[int, int]:
        return validity(self.system, self.sv, self.ref, self.fields)


@dataclass
class Param:
    system: str
    kind: str                   # iono, utc, time_offset
    fields: dict[str, Any]
    valid_from: int
    valid_until: int
    received: int
    source: str
    ref: int = 0                # reference time when broadcast (tot, t0G), else received


def gps_fit_hours(fit_flag: int, iodc: int) -> float:
    """IS-GPS-200 Table 20-XII: the curve fit interval from the flag and IODC."""
    if not fit_flag:
        return 4.0
    if 240 <= iodc <= 247:
        return 8.0
    if 248 <= iodc <= 255 or iodc == 496:
        return 14.0
    if 497 <= iodc <= 503 or 1021 <= iodc <= 1023:
        return 26.0
    return 6.0


def validity(system: str, sv: int, ref: int, fields: dict[str, int]) -> tuple[int, int]:
    """(valid_from, valid_until) of an ephemeris, Unix seconds."""
    if system == "gps":
        half = gps_fit_hours(fields.get("fit_interval", 0), fields.get("iodc", 0)) * HOUR / 2
        return int(ref - half), int(ref + half)
    if system == "qzss":
        return ref - HOUR, ref + HOUR
    if system == "gal":
        return ref, ref + (2 if sv in GAL_ECCENTRIC else 4) * HOUR
    if system == "bds":
        # MEO, IGSO and GEO alike (day 353, worst case, 10 m rule): MEO/IGSO 7.7 m at
        # +3 h, 1.6 m at -1 h; GEO (C01-C04, with the GEO transform) 4.9 m at +3 h,
        # 1.5 m at -1 h. GEO kept +-1 h until 2026-12-21, which left the GEOs out for
        # the last 16 min of every hour: toe is on the hour, broadcast from toe.
        return ref - HOUR, ref + 3 * HOUR
    if system == "glo":
        return ref - 1800, ref + 1800
    raise ValueError(f"unknown system {system}")
