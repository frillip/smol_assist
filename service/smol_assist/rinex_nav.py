"""RINEX navigation files to store records: every ephemeris, and the header's parameters.

RINEX gives physical values: angles in radians, times in seconds, accuracies
in metres. Each is converted to the broadcast integer (fields.py) and checked
against its field's width. RINEX writes 12 significant digits, enough for
every field to come back exactly; the store's cross-check against NTRIP
(store.py) relies on that.

Handled: RINEX 3.0x mixed or single-system navigation files (GPS, Galileo
I/NAV, BeiDou, QZSS, GLONASS records; NavIC, SBAS and Galileo F/NAV are
skipped), and RINEX 2 GPS navigation files.
"""

from __future__ import annotations

import logging
import re
from calendar import timegm

from . import gnsstime as gt
from .fields import (BDS_EPH, BDS_UTC, GAL_EPH, GAL_GGTO, GAL_IONO, GAL_UTC, GLO_EPH, GPS_EPH, GPS_UTC,
                     KLOBUCHAR_ALPHA, KLOBUCHAR_BETA, FieldError, check, sisa_index, to_int, ura_index)
from .records import HOUR, Ephemeris, Param

logger = logging.getLogger("smol_assist.rinex")

PI = 3.1415926535898          # the value the GPS ICD defines for semicircle conversion
SYSTEM_LETTERS = {"G": "gps", "E": "gal", "C": "bds", "J": "qzss", "R": "glo"}
FIRST_LINE = re.compile(r"([GRECJIS])(\d\d) (\d{4}) (\d\d) (\d\d) (\d\d) (\d\d) (\d\d)")

GAL_INAV_CLOCK = 1 << 9       # data source bit 9: af0-af2, toc for (E1, E5b): an I/NAV record
GAL_FNAV_CLOCK = 1 << 8


class NavFile:
    """Everything one file gave: ephemerides, parameter sets, and what was skipped."""

    def __init__(self) -> None:
        self.ephemerides: list[Ephemeris] = []
        self.params: list[Param] = []
        self.leap_seconds: int | None = None
        # (dt_ls, dt_lsf, wn_lsf, dn) from a RINEX 3 LEAP SECONDS line: the announcement
        self.leap_detail: tuple[int, int | None, int | None, int | None] | None = None
        self.skipped: dict[str, int] = {}

    def skip(self, why: str) -> None:
        self.skipped[why] = self.skipped.get(why, 0) + 1


def _f(text: str) -> float | None:
    text = text.strip().replace("D", "E").replace("d", "e")
    return float(text) if text else None


def _values(line: str, start: int, count: int = 4, width: int = 19) -> list[float | None]:
    line = line.rstrip("\n").ljust(start + count * width)
    return [_f(line[start + i * width:start + (i + 1) * width]) for i in range(count)]


def _semi(radians: float) -> float:
    return radians / PI


def parse(text: str, source: str, received: int, leap: int = gt.DEFAULT_LEAP_SECONDS) -> NavFile:
    lines = text.splitlines()
    version = float(lines[0][:9])
    out = NavFile()
    end = next(i for i, line in enumerate(lines) if line[60:80].strip() == "END OF HEADER")
    header = lines[:end]
    # The GPS-UTC offset everywhere in this file: its own LEAP SECONDS line if it has
    # one, else the one supplied (the store's current), the compiled default only
    # when there is neither (a first start).
    if version >= 3:
        _header_v3(header, out, source, received, leap)
    else:
        _header_v2(header, out, source, received, leap)
    if out.leap_seconds is not None:
        leap = out.leap_seconds
    body = lines[end + 1:]

    if version < 3:
        _body_v2(body, out, source, received, leap)
        return out

    i = 0
    while i < len(body):
        line = body[i]
        match = FIRST_LINE.match(line)
        if not match:
            i += 1
            continue
        j = i + 1
        while j < len(body) and body[j][:1] == " ":
            j += 1
        block = body[i:j]
        i = j
        system = SYSTEM_LETTERS.get(match.group(1))
        if system is None:
            out.skip(f"system {match.group(1)}")
            continue
        try:
            record = _record_v3(system, int(match.group(2)), match, block, source, received, leap)
        except (FieldError, ValueError, TypeError, IndexError) as exc:
            out.skip(f"{system} bad record")
            logger.debug("%s: %s%s refused: %s", source, match.group(1), match.group(2), exc)
            continue
        if record is None:
            out.skip(f"{system} not used")
        else:
            out.ephemerides.append(record)
    return out


# --- RINEX 3 records ----------------------------------------------------------------------

def _orbits(block: list[str]) -> list[list[float | None]]:
    """Line 0's three clock values, then four values per broadcast orbit line."""
    rows = [_values(block[0], 23, 3)]
    rows += [_values(line, 4) for line in block[1:]]
    return rows


def _kepler(table, sv_fields: dict, rows) -> None:
    """The Keplerian orbit, common to GPS, QZSS, Galileo and BeiDou rows 1-5."""
    _, crs, delta_n, m0 = rows[1]
    cuc, e, cus, sqrt_a = rows[2]
    _, cic, omega0, cis = rows[3]
    i0, crc, omega, omega_dot = rows[4]
    idot = rows[5][0]
    sv_fields.update({
        "crs": to_int(table, "crs", crs), "crc": to_int(table, "crc", crc),
        "delta_n": to_int(table, "delta_n", _semi(delta_n)),
        "m0": to_int(table, "m0", _semi(m0)), "omega0": to_int(table, "omega0", _semi(omega0)),
        "i0": to_int(table, "i0", _semi(i0)), "omega": to_int(table, "omega", _semi(omega)),
        "omega_dot": to_int(table, "omega_dot", _semi(omega_dot)),
        "idot": to_int(table, "idot", _semi(idot)),
        "cuc": to_int(table, "cuc", cuc), "cus": to_int(table, "cus", cus),
        "cic": to_int(table, "cic", cic), "cis": to_int(table, "cis", cis),
        "e": to_int(table, "e", e), "sqrt_a": to_int(table, "sqrt_a", sqrt_a),
    })


def _calendar(match) -> tuple[int, int, int, int, int, int]:
    return tuple(int(match.group(k)) for k in range(3, 9))


def _record_v3(system, sv, match, block, source, received, leap) -> Ephemeris | None:
    rows = _orbits(block)
    calendar = _calendar(match)
    if system == "glo":
        return _glonass(sv, calendar, rows, source, received)

    af0, af1, af2 = rows[0]
    toe_sow = rows[3][0]
    week = int(rows[5][2])
    fields: dict[str, int] = {}

    if system in ("gps", "qzss"):
        table = GPS_EPH
        _kepler(table, fields, rows)
        accuracy, health, tgd, iodc = rows[6]
        fit = rows[7][1] if len(rows) > 7 and rows[7][1] is not None else 0.0
        if system == "gps":
            fit_flag = 0 if fit in (0.0, 4.0) else 1      # RINEX gives GPS fit in hours
        else:
            fit_flag = int(fit)                           # and QZSS as the flag
        toc_sow = (timegm(calendar) - gt.GPS_EPOCH) % gt.WEEK
        fields.update({
            "week": week % 1024, "ura": ura_index(accuracy), "health": int(health),
            "fit_interval": fit_flag, "tgd": to_int(table, "tgd", tgd), "iodc": int(iodc),
            "iode": int(rows[1][0]), "toc": to_int(table, "toc", toc_sow),
            "toe": to_int(table, "toe", toe_sow),
            "af0": to_int(table, "af0", af0), "af1": to_int(table, "af1", af1),
            "af2": to_int(table, "af2", af2),
        })
        ref = gt.gpst_to_unix(week, toe_sow, leap)
        return Ephemeris(system, sv, ref, fields, received, source, iod=fields["iode"])

    if system == "gal":
        sources = int(rows[5][1])
        if not sources & GAL_INAV_CLOCK:
            return None                                   # F/NAV: not what MGA-GAL-EPH carries
        table = GAL_EPH
        _kepler(table, fields, rows)
        sisa, health, bgd_e5a, bgd_e5b = rows[6]
        health = int(health)
        toc_sow = (timegm(calendar) - gt.GPS_EPOCH) % gt.WEEK
        fields.update({
            "week": (week - gt.GST_WEEK_OFFSET) % 4096,   # RINEX gives the GPS-aligned week
            "iod_nav": int(rows[1][0]), "sisa": sisa_index(sisa),
            "toc": to_int(table, "toc", toc_sow), "toe": to_int(table, "toe", toe_sow),
            "af0": to_int(table, "af0", af0), "af1": to_int(table, "af1", af1),
            "af2": to_int(table, "af2", af2),
            "bgd_e1e5a": to_int(table, "bgd_e1e5a", bgd_e5a), "bgd_e1e5b": to_int(table, "bgd_e1e5b", bgd_e5b),
            # RINEX health bits: 0 E1B DVS, 1-2 E1B HS, 3 E5a DVS, 4-5 E5a HS, 6 E5b DVS, 7-8 E5b HS
            "e1b_dvs": health & 1, "e1b_hs": (health >> 1) & 3,
            "e5a_dvs": (health >> 3) & 1, "e5a_hs": (health >> 4) & 3,
            "e5b_dvs": (health >> 6) & 1, "e5b_hs": (health >> 7) & 3,
        })
        ref = gt.gpst_to_unix(week, toe_sow, leap)
        return Ephemeris(system, sv, ref, fields, received, source, iod=fields["iod_nav"])

    if system == "bds":
        table = BDS_EPH
        _kepler(table, fields, rows)
        accuracy, sat_h1, tgd1, tgd2 = rows[6]
        aodc = rows[7][1] if len(rows) > 7 and rows[7][1] is not None else 0.0
        toc_sow = (timegm(calendar) - gt.BDT_EPOCH) % gt.WEEK
        fields.update({
            "week": week % 8192, "urai": ura_index(accuracy), "sat_h1": int(sat_h1),
            "aode": int(rows[1][0]), "aodc": int(aodc),
            "toc": to_int(table, "toc", toc_sow), "toe": to_int(table, "toe", toe_sow),
            "a0": to_int(table, "a0", af0), "a1": to_int(table, "a1", af1), "a2": to_int(table, "a2", af2),
            "tgd1": to_int(table, "tgd1", tgd1), "tgd2": to_int(table, "tgd2", tgd2),
        })
        check(table, fields)
        ref = gt.bdt_to_unix(week, toe_sow, leap)
        return Ephemeris(system, sv, ref, fields, received, source)
    return None


def _glonass(sv, calendar, rows, source, received) -> Ephemeris:
    """GLONASS: the epoch is tb in UTC; the state vector is in km, km/s, km/s²."""
    table = GLO_EPH
    minus_tau, gamma, frame_time = rows[0]
    x, vx, ax, health = rows[1]
    y, vy, ay, channel = rows[2]
    z, vz, az, age = rows[3]
    ref = timegm(calendar)
    moscow = ref + gt.GLONASS_UTC
    tb = (moscow % gt.DAY) // 900
    tk_s = int((frame_time + gt.GLONASS_UTC) % gt.DAY)
    fields = {
        "freq_channel": int(channel), "tb": int(tb),
        "tk": ((tk_s // 3600) << 7) | (((tk_s % 3600) // 60) << 1) | (1 if tk_s % 60 >= 30 else 0),
        "x": to_int(table, "x", x), "y": to_int(table, "y", y), "z": to_int(table, "z", z),
        "vx": to_int(table, "vx", vx), "vy": to_int(table, "vy", vy), "vz": to_int(table, "vz", vz),
        "ax": to_int(table, "ax", ax), "ay": to_int(table, "ay", ay), "az": to_int(table, "az", az),
        "gamma_n": to_int(table, "gamma_n", gamma),
        "tau_n": to_int(table, "tau_n", -minus_tau),     # RINEX gives -tau_n
        "bn": 4 if health else 0,                        # RINEX 3.04 gives only the MSB of Bn
        "en": int(age),
    }
    if len(rows) > 4 and rows[4][1] is not None:         # RINEX 3.05 adds delta tau_n
        fields["delta_tau_n"] = to_int(table, "delta_tau_n", rows[4][1])
    return Ephemeris("glo", sv, ref, fields, received, source)


# --- RINEX 2 GPS records --------------------------------------------------------------------

def _body_v2(body, out: NavFile, source, received, leap) -> None:
    i = 0
    while i + 7 < len(body):
        line = body[i]
        if len(line) < 22 or not line[1].isdigit():
            i += 1
            continue
        block = body[i:i + 8]
        i += 8
        try:
            sv = int(line[:2])
            yy, mo, d, h, mi = (int(line[k:k + 3]) for k in (2, 5, 8, 11, 14))
            sec = float(line[17:22])
            calendar = (yy + (2000 if yy < 80 else 1900), mo, d, h, mi, int(sec))
            rows = [_values(line, 22, 3)] + [_values(b, 3) for b in block[1:]]
            out.ephemerides.append(_gps_from_rows(sv, calendar, rows, source, received, leap))
        except (FieldError, ValueError, TypeError, IndexError) as exc:
            out.skip("gps bad record")
            logger.debug("%s: G%s refused: %s", source, line[:2], exc)


def _gps_from_rows(sv, calendar, rows, source, received, leap) -> Ephemeris:
    table = GPS_EPH
    fields: dict[str, int] = {}
    _kepler(table, fields, rows)
    af0, af1, af2 = rows[0]
    toe_sow = rows[3][0]
    week = int(rows[5][2])
    accuracy, health, tgd, iodc = rows[6]
    fit = rows[7][1] if rows[7][1] is not None else 0.0
    toc_sow = (timegm(calendar) - gt.GPS_EPOCH) % gt.WEEK
    fields.update({
        "week": week % 1024, "ura": ura_index(accuracy), "health": int(health),
        "fit_interval": 0 if fit in (0.0, 4.0) else 1, "tgd": to_int(table, "tgd", tgd),
        "iodc": int(iodc), "iode": int(rows[1][0]),
        "toc": to_int(table, "toc", toc_sow), "toe": to_int(table, "toe", toe_sow),
        "af0": to_int(table, "af0", af0), "af1": to_int(table, "af1", af1), "af2": to_int(table, "af2", af2),
    })
    return Ephemeris("gps", sv, gt.gpst_to_unix(week, toe_sow, leap), fields, received, source,
                     iod=fields["iode"])


# --- headers: ionosphere, UTC, leap seconds -------------------------------------------------

def _klobuchar(alpha, beta) -> dict:
    return {"alpha": [int(round(a / f.scale)) for a, f in zip(alpha, KLOBUCHAR_ALPHA)],
            "beta": [int(round(b / f.scale)) for b, f in zip(beta, KLOBUCHAR_BETA)]}


def _utc_window(system: str, ref: int) -> tuple[int, int]:
    if system == "gps":
        return ref - 70 * HOUR, ref + 74 * HOUR       # IS-GPS-200 Table 20-XIII
    return ref - 72 * HOUR, ref + 72 * HOUR           # QZSS Table 4.1.1-2; Galileo proposed


def _header_v3(header, out: NavFile, source, received, supplied: int) -> None:
    iono: dict[str, list] = {}
    bds_iono: dict[int, tuple[str, list, list]] = {}
    corr: dict[str, tuple[float, float, int, int]] = {}
    for line in header:
        label = line[60:80].strip()
        if label == "IONOSPHERIC CORR":
            kind = line[:4].strip()
            values = [_f(line[5 + 12 * k:17 + 12 * k]) or 0.0 for k in range(4)]
            if kind in ("BDSA", "BDSB") and line[56:58].strip():
                mark = line[54:55]
                entry = bds_iono.setdefault(int(line[56:58]), (mark, [], []))
                entry[1 if kind == "BDSA" else 2][:] = values
                bds_iono[int(line[56:58])] = (mark, entry[1], entry[2])
            else:
                iono[kind] = values
        elif label == "TIME SYSTEM CORR":
            try:
                corr[line[:4].strip()] = (_f(line[5:22]), _f(line[22:38]), int(line[38:45]), int(line[45:50]))
            except (TypeError, ValueError):
                continue
        elif label == "LEAP SECONDS":
            try:
                out.leap_seconds = int(line[:6])
                future, wn_lsf, dn = (int(line[k:k + 6]) if line[k:k + 6].strip() else None for k in (6, 12, 18))
            except ValueError:
                continue
            out.leap_detail = (out.leap_seconds, future, wn_lsf, dn)

    leap = out.leap_seconds if out.leap_seconds is not None else supplied
    # The leap announcement (dt_lsf, wn_lsf, dn) only as the file states it: many
    # station files write ΔtLS alone, and a made-up WN_LSF/DN would be served as if
    # broadcast. Without it they stay None, for the store to fill from a file that
    # has them (Store.param), as for RINEX 2.
    _, future, wn_lsf_full, dn = out.leap_detail or (leap, None, None, None)
    announced = None not in (future, wn_lsf_full, dn)
    leap_fields = {"dt_ls": leap, "dt_lsf": future if announced else None,
                   "wn_lsf": wn_lsf_full % 256 if announced else None,   # GPS week; GST = GPS - 1024
                   "dn": dn if announced else None}                       # 1-7, 1 = Sunday

    def add(system, kind, fields, window, ref=0):
        out.params.append(Param(system, kind, fields, window[0], window[1], received, source, ref or received))

    for system, (kind, a0_scale_tot) in {"gps": ("GPUT", 4096), "qzss": ("QZUT", 4096),
                                         "gal": ("GAUT", 3600)}.items():
        if kind in corr:
            a0, a1, t, w = corr[kind]
            if w == 0 and a0 == 0 and a1 == 0:
                continue
            table = GAL_UTC if system == "gal" else GPS_UTC
            try:
                fields = {"a0": to_int(table, "a0", a0), "a1": to_int(table, "a1", a1),
                          "tot": to_int(table, "tot", t), "wnt": w % 256, **leap_fields}
            except FieldError as exc:
                logger.info("%s: %s refused: %s", source, kind, exc)
                continue
            ref = gt.gpst_to_unix(w, t, leap)
            add(system, "utc", fields, _utc_window(system, ref), ref)
            iono_kind = {"gps": ("GPSA", "GPSB"), "qzss": ("QZSA", "QZSB")}.get(system)
            if iono_kind and iono_kind[0] in iono and iono_kind[1] in iono:
                add(system, "iono", _klobuchar(iono[iono_kind[0]], iono[iono_kind[1]]),
                    _utc_window(system, ref), ref)

    if "GAGP" in corr:
        a0, a1, t, w = corr["GAGP"]
        try:
            fields = {"a0g": to_int(GAL_GGTO, "a0g", a0), "a1g": to_int(GAL_GGTO, "a1g", a1),
                      "t0g": to_int(GAL_GGTO, "t0g", t), "wn0g": w % 64}
            ref = gt.gpst_to_unix(w, t, leap)
            add("gal", "time_offset", fields, (ref - 72 * HOUR, ref + 72 * HOUR), ref)
        except FieldError as exc:
            logger.info("%s: GAGP refused: %s", source, exc)

    if "GAL" in iono:
        ai0, ai1, ai2, _ = iono["GAL"]
        try:
            fields = {"ai0": to_int(GAL_IONO, "ai0", ai0), "ai1": to_int(GAL_IONO, "ai1", ai1),
                      "ai2": to_int(GAL_IONO, "ai2", ai2)}
            add("gal", "iono", fields, (received, received + 24 * HOUR))   # proposed
        except FieldError as exc:
            logger.info("%s: GAL iono refused: %s", source, exc)

    if bds_iono:
        # Per-satellite sets with an hour letter (A = 00h): take the latest hour's.
        mark, alpha, beta = max(bds_iono.values(), key=lambda e: e[0])
        if alpha and beta:
            add("bds", "iono", _klobuchar(alpha, beta), (received, received + 24 * HOUR))
    elif "BDSA" in iono and "BDSB" in iono:
        add("bds", "iono", _klobuchar(iono["BDSA"], iono["BDSB"]), (received, received + 24 * HOUR))

    if "BDUT" in corr:
        a0, a1, t, w = corr["BDUT"]
        # IGS merged files write zeros here. BeiDou's announcement is in
        # BDT weeks and days 0-6 (0 = Sunday), so it needs the file's own.
        if not (a0 == 0 and a1 == 0) and announced:
            try:
                fields = {"a0": to_int(BDS_UTC, "a0", a0), "a1": to_int(BDS_UTC, "a1", a1),
                          "dt_ls": leap - gt.BDT_GPST, "dt_lsf": future - gt.BDT_GPST,
                          "wn_lsf": (wn_lsf_full - gt.BDT_WEEK_OFFSET) % 256, "dn": dn - 1,
                          "wn_rec": w % 256}
                add("bds", "utc", fields, (received, received + 7 * 24 * HOUR))
            except FieldError as exc:
                logger.info("%s: BDUT refused: %s", source, exc)


def _header_v2(header, out: NavFile, source, received, supplied: int) -> None:
    alpha = beta = utc = None
    for line in header:
        label = line[60:80].strip()
        if label == "ION ALPHA":
            alpha = [_f(line[2 + 12 * k:14 + 12 * k]) or 0.0 for k in range(4)]
        elif label == "ION BETA":
            beta = [_f(line[2 + 12 * k:14 + 12 * k]) or 0.0 for k in range(4)]
        elif label == "DELTA-UTC: A0,A1,T,W":
            utc = (_f(line[3:22]), _f(line[22:41]), int(line[41:50]), int(line[50:59]))
        elif label == "LEAP SECONDS":
            out.leap_seconds = int(line[:6])
    leap = out.leap_seconds if out.leap_seconds is not None else supplied
    if utc is None:
        return
    a0, a1, t, w = utc
    try:
        fields = {"a0": to_int(GPS_UTC, "a0", a0), "a1": to_int(GPS_UTC, "a1", a1),
                  "tot": to_int(GPS_UTC, "tot", t), "wnt": w % 256,
                  "dt_ls": leap, "dt_lsf": None, "wn_lsf": None, "dn": None}
    except FieldError as exc:
        logger.info("%s: DELTA-UTC refused: %s", source, exc)
        return
    # RINEX 2 has no leap second announcement (dt_lsf, wn_lsf, dn): left None for
    # the store to fill from the newest RINEX 3 LEAP SECONDS line it has.
    ref = gt.gpst_to_unix(w, t, leap)
    window = _utc_window("gps", ref)
    out.params.append(Param("gps", "utc", fields, *window, received, source, ref))
    if alpha and beta:
        out.params.append(Param("gps", "iono", _klobuchar(alpha, beta), *window, received, source, ref))
