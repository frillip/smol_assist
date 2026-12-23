"""From the answer's items to the frames a receiver gets, in injection order (API).

Order: time and position first (the client's own), then per constellation
UTC / time offset, ionosphere, ephemerides; constellations GPS, Galileo,
BeiDou, QZSS, GLONASS.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from smol_assist import ubx_mga

from .fetch import Item

ORDER_GNSS = ("gps", "gal", "bds", "qzss", "glo")
ORDER_KIND = ("utc", "time_offset", "iono", "ephemeris")


@dataclass
class Built:
    frames: list[tuple[str, bytes]] = field(default_factory=list)     # (what, frame)
    skipped: list[tuple[str, str]] = field(default_factory=list)      # (what, why)


def describe(item: Item) -> str:
    return f"{item.gnss.upper()} {item.kind}" + (f" sv {item.sv}" if item.sv is not None else "")


def sort_key(item: Item) -> tuple:
    g = ORDER_GNSS.index(item.gnss) if item.gnss in ORDER_GNSS else len(ORDER_GNSS)
    return (g, ORDER_KIND.index(item.kind), item.sv or 0)


def build(items: list[Item], takes=None) -> Built:
    """Encode each item from its fields with the shared encoder. takes(gnss, sv, kind) says
    whether this receiver accepts it (Identity.takes); None: everything."""
    out = Built()
    for item in sorted(items, key=sort_key):
        what = describe(item)
        if takes is not None and not takes(item.gnss, item.sv, item.kind):
            out.skipped.append((what, "not taken by this receiver"))
            continue
        try:
            if item.kind == "ephemeris":
                frame = ubx_mga.ephemeris(item.gnss, item.sv, item.fields)
            else:
                frame = ubx_mga.parameters(item.gnss, item.kind, item.fields)
        except ubx_mga.EncodeError as exc:
            out.skipped.append((what, str(exc)))
            continue
        if frame is None:
            out.skipped.append((what, "no MGA message for it"))
            continue
        out.frames.append((what, frame))
    return out


def leap_seconds(items: list[Item]) -> int | None:
    """GPS-UTC leap seconds from the GPS UTC set, for MGA-INI-TIME_UTC (None: unknown)."""
    for item in items:
        if item.gnss == "gps" and item.kind == "utc" and isinstance(item.fields.get("dt_ls"), int):
            return item.fields["dt_ls"]
    return None
