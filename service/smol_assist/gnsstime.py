"""GNSS time scales to Unix seconds (UTC), and back to week and second of week.

Every time the store keeps is Unix seconds, UTC: validity windows, reference
times, receive times. The system times (GPST, GST, BDT, GLONASS Moscow time)
appear only at the edges, in the broadcast fields and in RINEX.

GPST and GST run together; GST weeks count from 1999-08-22 (GPS week 1024).
BDT runs 14 s behind GPST and counts weeks from 2006-01-01. GLONASS time is
UTC(SU) + 3 h, leap seconds included. UTC = GPST - leap seconds.
"""

from __future__ import annotations

from calendar import timegm

WEEK = 604800
DAY = 86400

GPS_EPOCH = 315964800          # 1980-01-06 00:00:00 UTC, when GPST = UTC
BDT_EPOCH = 1136073600         # 2006-01-01 00:00:00 UTC, when BDT = UTC
GST_WEEK_OFFSET = 1024         # GST week 0 is GPS week 1024
BDT_WEEK_OFFSET = 1356         # BDT week 0 = GPS week 1356 (2006-01-01)
BDT_GPST = 14                  # GPST - BDT, seconds
GLONASS_UTC = 3 * 3600         # GLONASS time - UTC(SU)

DEFAULT_LEAP_SECONDS = 18      # GPST - UTC since 2017; the store uses the broadcast value when it has one


def gpst_to_unix(week: int, sow: float, leap: int) -> int:
    return int(round(GPS_EPOCH + week * WEEK + sow - leap))


def bdt_to_unix(week: int, sow: float, leap: int) -> int:
    return int(round(BDT_EPOCH + week * WEEK + sow - (leap - BDT_GPST)))


def gpst_calendar_to_unix(calendar: tuple[int, ...], leap: int) -> int:
    """A calendar date written in GPST (or GST), as RINEX writes epochs."""
    return timegm(calendar) - leap


def bdt_calendar_to_unix(calendar: tuple[int, ...], leap: int) -> int:
    return timegm(calendar) - (leap - BDT_GPST)


def gpst_week_sow(unix: float, leap: int) -> tuple[int, float]:
    t = unix + leap - GPS_EPOCH
    return int(t // WEEK), t % WEEK


def bdt_week_sow(unix: float, leap: int) -> tuple[int, float]:
    t = unix + (leap - BDT_GPST) - BDT_EPOCH
    return int(t // WEEK), t % WEEK


def nearest_week(truncated: int, modulus: int, reference_week: int) -> int:
    """The full week number nearest reference_week whose low bits are truncated.

    RTCM gives GPS weeks modulo 1024, GST modulo 4096, BDT modulo 8192.
    """
    base = reference_week - reference_week % modulus + truncated
    candidates = (base - modulus, base, base + modulus)
    return min(candidates, key=lambda w: abs(w - reference_week))


def nearest_sow_instant(week_start_unix: int, sow: float, near: float) -> int:
    """sow placed in the week (this, previous or next) that puts it nearest `near`.

    Ephemerides from a stream carry toe as a second of week only; near a week
    boundary the record's week is the one that puts toe nearest now.
    """
    candidates = [week_start_unix + k * WEEK + sow for k in (-1, 0, 1)]
    return int(round(min(candidates, key=lambda t: abs(t - near))))


def glonass_tb_to_unix(tb: int, near: float) -> int:
    """GLONASS tb (15 min units into the Moscow day) as the UTC instant nearest `near`."""
    moscow = near + GLONASS_UTC
    day_start = moscow - moscow % DAY
    candidates = [day_start + k * DAY + tb * 900 - GLONASS_UTC for k in (-1, 0, 1)]
    return int(round(min(candidates, key=lambda t: abs(t - near))))
