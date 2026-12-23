"""Light checks on RINEX navigation files, enough to tell a usable file from a bad one.

Not a parser: it reads the header's version and type, then finds each record's
first line, counts records per system and keeps the newest epoch. Decoding the
records into broadcast integers is the store's job, later.
"""

from __future__ import annotations

import gzip
import io
import re
from calendar import timegm
from dataclasses import dataclass, field


MAX_TEXT_BYTES = 128 * 1024 * 1024   # decompressed; the daily merged file is ~12 MB
HEADER_MAX_LINES = 500

# RINEX 3/4 record first line: system, PRN, then the epoch as written,
# "G01 2026 12 19 00 00 00". Continuation lines start with spaces.
V3_FIRST = re.compile(r"([GRECJIS])(\d\d) (\d{4}) (\d\d) (\d\d) (\d\d) (\d\d) (\d\d)")


class RinexError(ValueError):
    """Not a RINEX navigation file, or one with no records."""


@dataclass
class SystemCount:
    records: int = 0
    newest: int | None = None   # Unix seconds of the newest epoch, in the system's own time scale


@dataclass
class NavSummary:
    version: str
    systems: dict[str, SystemCount] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "rinex_version": self.version,
            "systems": {s: {"newest": c.newest, "records": c.records}
                        for s, c in sorted(self.systems.items())},
        }


def read_gzip_text(path) -> str:
    """Decompress a whole gzip file, refusing one that expands past MAX_TEXT_BYTES."""
    try:
        with gzip.open(path, "rb") as stream:
            raw = stream.read(MAX_TEXT_BYTES + 1)
    except (OSError, EOFError) as exc:
        raise RinexError(f"bad gzip data: {exc}") from exc
    if len(raw) > MAX_TEXT_BYTES:
        raise RinexError(f"expands past {MAX_TEXT_BYTES} bytes")
    return raw.decode("ascii", errors="replace")


def _epoch(year: int, month: int, day: int, hour: int, minute: int, second: int) -> int:
    return timegm((year, month, day, hour, minute, second, 0, 0, 0))


def _count(summary: NavSummary, system: str, epoch: int) -> None:
    count = summary.systems.setdefault(system, SystemCount())
    count.records += 1
    if count.newest is None or epoch > count.newest:
        count.newest = epoch


def summarise(text: str, rinex2_system: str = "G") -> NavSummary:
    """Check the header and count records.

    rinex2_system names the system of a RINEX 2 file, which says it only by
    its file type ('N' GPS, 'G' GLONASS). Only GPS RINEX 2 files are fetched.
    """
    lines = io.StringIO(text)
    first = lines.readline()
    if first[60:80].strip() != "RINEX VERSION / TYPE":
        raise RinexError("first line is not RINEX VERSION / TYPE")
    version = first[:9].strip()
    try:
        major = int(float(version))
    except ValueError as exc:
        raise RinexError(f"bad RINEX version {version!r}") from exc
    if first[20:21] != "N":
        raise RinexError(f"not a GPS or mixed navigation file (type {first[20:21]!r})")
    if major not in (2, 3):
        raise RinexError(f"RINEX {version} is not handled")

    for _ in range(HEADER_MAX_LINES):
        line = lines.readline()
        if not line:
            raise RinexError("no END OF HEADER")
        if line[60:80].strip() == "END OF HEADER":
            break
    else:
        raise RinexError("no END OF HEADER")

    summary = NavSummary(version)
    for line in lines:
        if major == 3:
            match = V3_FIRST.match(line)
            if match:
                y, mo, d, h, mi, s = (int(match.group(i)) for i in range(3, 9))
                _count(summary, match.group(1), _epoch(y, mo, d, h, mi, s))
            continue
        # RINEX 2 GPS: (I2, 5I3, F5.1), " 1 26 12 20  0  0  0.0". A first line
        # has a PRN in columns 1-2; continuation lines start with three spaces.
        if len(line) < 22 or not line[1].isdigit():
            continue
        try:
            fields = [int(line[i:i + 3]) for i in (2, 5, 8, 11, 14)]
            second = int(float(line[17:22]))
        except ValueError:
            continue
        yy, mo, d, h, mi = fields
        year = yy + (2000 if yy < 80 else 1900)
        _count(summary, rinex2_system, _epoch(year, mo, d, h, mi, second))

    if not summary.systems:
        raise RinexError("no navigation records")
    return summary
