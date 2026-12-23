"""/assist: what a client gets, built from the store.

Request parsing and response building, kept apart from Flask so they can be
tested directly. The API is API.md.
"""

from __future__ import annotations

import base64
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from . import orbit, ubx_mga
from .store import Store, healthy, source_class

NAMES = ("gps", "glo", "gal", "bds", "qzss", "navic", "sbas")
SERVED = ("gps", "gal", "bds", "qzss", "glo")         # NavIC and SBAS: accepted, nothing yet
PARTS = ("eph", "alm", "iono", "utc")
CONTENTS = ("fields", "ubx")   # what each record carries; a list, named explicitly
DEFAULT_PARTS = ("eph", "iono", "utc")
MARGIN = 15 * 60               # a record is served only if valid for at least this long (§8.1)
LOOK_AHEAD = (0, 1800, 3600)   # visibility checked now, in 30 min and in an hour
EXPIRY_STEP = 300              # expires is found by stepping through time this finely
EXPIRY_HORIZON = LOOK_AHEAD[-1]   # no further than the visibility filter looked: satellites
                                  # rising after it are not in the response
EXPIRY_MIN_ELEVATION = 5.0     # counted as usable for a fix only this high, whatever the
                               # mask (the mask lets low ones through for acquisition)
EARTH_RADIUS_M = 6371008.8
PARAM_KINDS = {"gps": ("iono", "utc"), "qzss": ("iono", "utc"), "gal": ("iono", "utc", "time_offset"),
               "bds": ("iono", "utc"), "glo": ("time_offset",)}


class RequestError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class Query:
    gnss: tuple[str, ...]
    parts: tuple[str, ...]
    content: tuple[str, ...]
    lat: float | None = None
    lon: float | None = None
    lat_prec: int = 0
    lon_prec: int = 0
    mask: float = -5.0
    fmt: str = "json"

    def cache_key(self) -> tuple:
        return (self.gnss, self.parts, self.content, self.lat, self.lon, self.lat_prec, self.lon_prec, self.mask,
                self.fmt)


def _list(args: Mapping[str, str], name: str, allowed, default, code) -> tuple[str, ...]:
    raw = args.get(name)
    if raw is None:
        return tuple(default)
    items = [x.strip().lower() for x in raw.split(",") if x.strip()]
    bad = [x for x in items if x not in allowed]
    if bad or not items:
        raise RequestError(400, code, f"{name} takes a comma list of {', '.join(allowed)}")
    return tuple(x for x in allowed if x in items)      # canonical order, no repeats


def _precision(raw: str) -> int:
    try:
        return min(6, max(0, -Decimal(raw).as_tuple().exponent))
    except (InvalidOperation, TypeError) as exc:
        raise RequestError(400, "invalid_prec", "Unable to infer coordinate precision") from exc


def parse_query(args: Mapping[str, str]) -> Query:
    gnss = _list(args, "gnss", NAMES, NAMES, "invalid_gnss")
    parts = _list(args, "include", PARTS, DEFAULT_PARTS, "invalid_include")
    fmt = args.get("format", "json")
    if fmt not in ("json", "ubx"):
        raise RequestError(400, "invalid_format", "format must be json or ubx")
    content = _list(args, "content", CONTENTS, ("fields",) if fmt == "json" else ("ubx",), "invalid_content")
    if fmt == "ubx" and content != ("ubx",):
        raise RequestError(400, "invalid_content", "format=ubx returns UBX frames only: content=ubx or none")

    lat_raw, lon_raw = args.get("lat"), args.get("lon")
    if (lat_raw is None) != (lon_raw is None):
        raise RequestError(400, "incomplete_coordinates", "lat and lon must be supplied together")
    if lat_raw is None:
        if "prec" in args or "mask" in args:
            raise RequestError(400, "prec_without_position", "prec and mask need lat and lon")
        return Query(gnss, parts, content, fmt=fmt)
    try:
        lat, lon = float(lat_raw), float(lon_raw)
    except ValueError as exc:
        raise RequestError(400, "invalid_coordinates", "lat and lon must be decimal numbers") from exc
    if not (math.isfinite(lat) and -90.0 <= lat <= 90.0):
        raise RequestError(400, "invalid_lat", "lat must be between -90 and 90 degrees")
    if not (math.isfinite(lon) and -180.0 <= lon <= 180.0):
        raise RequestError(400, "invalid_lon", "lon must be between -180 and 180 degrees")
    prec = args.get("prec")
    if prec is not None and not re.fullmatch(r"[0-6]", prec):
        raise RequestError(400, "invalid_prec", "prec must be an integer between 0 and 6")
    lat_prec = int(prec) if prec is not None else _precision(lat_raw)
    lon_prec = int(prec) if prec is not None else _precision(lon_raw)
    mask = -5.0
    if "mask" in args:
        try:
            mask = float(args["mask"])
        except ValueError as exc:
            raise RequestError(400, "invalid_mask", "mask must be a number of degrees") from exc
        if not (math.isfinite(mask) and -10.0 <= mask <= 30.0):
            raise RequestError(400, "invalid_mask", "mask must be between -10 and 30 degrees")
    # Round on the server too: two requests from one cell share a cache entry.
    return Query(gnss, parts, content, round(lat, lat_prec), round(lon, lon_prec), lat_prec, lon_prec, mask, fmt)


def _radius_m(q: Query) -> int:
    """Half-diagonal of the rounding cell, as tzinfo v1."""
    lat_half, lon_half = 0.5 * 10 ** -q.lat_prec, 0.5 * 10 ** -q.lon_prec
    return math.ceil(EARTH_RADIUS_M * math.hypot(
        math.radians(lat_half), math.radians(lon_half) * math.cos(math.radians(q.lat))))


def _visible(entry, obs, now: int, mask: float) -> bool:
    for dt in LOOK_AHEAD:
        t = now + dt
        if t > entry.valid_until:
            break
        if orbit.elevation_deg(orbit.position(entry.eph, t), obs) >= mask:
            return True
    return False


def _ubx_ephemeris(entry) -> bytes | None:
    try:
        return ubx_mga.ephemeris(entry.eph.system, entry.eph.sv, entry.eph.fields)
    except ubx_mga.EncodeError:
        return None          # e.g. GLONASS from RINEX alone: no FT or M to send


def _record(entry, content: tuple[str, ...], frame: bytes | None) -> dict[str, Any]:
    e = entry.eph
    out: dict[str, Any] = {"sv": e.sv, "valid_from": entry.valid_from, "valid_until": entry.valid_until}
    if "fields" in content:
        classes = entry.classes
        out.update({
            **e.fields,
            "confirmed": len(classes) > 1,
            "received": e.received,
            "source": "ntrip" if any(c != "rinex" for c in classes) else "rinex",
            "sv": e.sv,
        })
    if "ubx" in content:
        out["ubx"] = base64.b64encode(frame).decode("ascii") if frame else None
    return out


def _expires(sets: list[list], obs, mask: float, now: int) -> int:
    """The last time, from now on and at most EXPIRY_HORIZON ahead, at which some
    requested constellation still has four records that are healthy, inside their
    windows and (with a position) at least EXPIRY_MIN_ELEVATION up. After it the
    set alone cannot give a fix (§8.1)."""
    mask = max(mask, EXPIRY_MIN_ELEVATION)
    ends = [en.valid_until for entries in sets for en in entries]
    if not ends:
        return now
    last = now - EXPIRY_STEP
    t = now
    while t <= min(max(ends), now + EXPIRY_HORIZON):
        for entries in sets:
            usable = 0
            for en in entries:
                if en.valid_from <= t <= en.valid_until and healthy(en) and (
                        obs is None or orbit.elevation_deg(orbit.position(en.eph, t), obs) >= mask):
                    usable += 1
                    if usable == 4:
                        break
            if usable == 4:
                break
        else:
            break                                   # no constellation has four at t
        last = t
        t += EXPIRY_STEP
    return max(last, now)


def build(store: Store, q: Query, now: int, cache_s: int = 0) -> dict[str, Any]:
    """The response. cache_s: how long it may be served from a cache after `now`;
    added to the margin so every record still has MARGIN left when delivered."""
    margin = MARGIN + cache_s
    obs = orbit.observer(q.lat, q.lon) if q.lat is not None else None
    gnss: dict[str, Any] = {}
    sources: set[str] = set()
    sets: list[list] = []
    eph_ends: list[int] = []
    param_ends: list[int] = []
    ubx: list[bytes] = []            # ephemeris frames, in response order
    param_ubx: list[bytes] = []      # parameter frames: injected before the ephemerides
    param_sources: set[str] = set()
    any_eph = False

    for name in q.gnss:
        block: dict[str, Any] = {}
        if name not in SERVED:
            if "eph" in q.parts:
                block["ephemeris"] = []
            gnss[name] = block
            continue
        if "eph" in q.parts:
            entries = store.serve(name, now, margin)
            if obs is not None:
                entries = [en for en in entries if _visible(en, obs, now, q.mask)]
            framed = [(en, _ubx_ephemeris(en) if "ubx" in q.content else None) for en in entries]
            if q.content == ("ubx",):
                framed = [(en, f) for en, f in framed if f]      # nothing to send: left out
            block["ephemeris"] = [_record(en, q.content, f) for en, f in framed]
            ubx += [f for _, f in framed if f]
            entries = [en for en, _ in framed]
            sets.append(entries)
            eph_ends += [en.valid_until for en in entries]
            any_eph = any_eph or bool(entries)
            for en in entries:
                sources |= en.classes
        if "alm" in q.parts:
            block["almanac"] = []                           # derived almanacs: not built yet
        for kind in PARAM_KINDS[name]:
            if kind == "time_offset" and "utc" not in q.parts:
                continue
            if kind in ("iono", "utc") and kind not in q.parts:
                continue
            p = store.param(name, kind, now, margin)
            if p is None:
                continue
            item: dict[str, Any] = {"valid_from": p.valid_from, "valid_until": p.valid_until}
            if "fields" in q.content:
                item.update({**p.fields, "source": "ntrip" if not p.source.startswith("rinex:") else "rinex"})
            if "ubx" in q.content:
                try:
                    frame = ubx_mga.parameters(name, kind, p.fields)
                except ubx_mga.EncodeError:
                    frame = None
                if frame is None and q.content == ("ubx",):
                    continue                                 # no MGA message, or not sendable
                item["ubx"] = base64.b64encode(frame).decode("ascii") if frame else None
                if frame:
                    param_ubx.append(frame)
            block[kind] = item
            param_ends.append(p.valid_until)
            param_sources.add(f"{name} {kind}: " + source_class(p.source).replace("ntrip:", "ntrip "))
        gnss[name] = block

    if "eph" in q.parts and not any_eph:
        raise RequestError(503, "not_ready", "No valid ephemeris for any requested constellation")

    if "eph" in q.parts:
        expires = _expires(sets, obs, q.mask, now)
    else:                                               # parameters only: until the first lapses
        expires = min(param_ends) if param_ends else now
    soonest = min(eph_ends + param_ends) if eph_ends or param_ends else now
    refresh_after = min(max(soonest - 600, now + 900), now + 7200)

    if q.fmt == "ubx":
        return {"ubx": b"".join(param_ubx + ubx), "expires": expires, "refresh_after": refresh_after}
    data = {"ephemeris": sorted(source_class(s).replace("ntrip:", "ntrip ") for s in sources),
            "parameters": sorted(param_sources)}
    if "alm" in q.parts:
        data["almanac"] = "not yet available"
    return {
        "data": data,
        "expires": expires,
        "generated": now,
        "gnss": gnss,
        "location": None if q.lat is None else {"lat": q.lat, "lon": q.lon, "radius_m": _radius_m(q)},
        "mask_deg": q.mask if q.lat is not None else None,
        "refresh_after": refresh_after,
        "version": 1,
    }
