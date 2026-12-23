"""This package's RTCM ephemeris decoder against pyrtcm's, as an independent reference.

pyrtcm (https://github.com/semuconsulting/pyrtcm) carries the RTCM 10403
message definitions for 1042, 1044, 1045 and 1046, which our RTCM 3.1 copy
lacks. It is a test-only dependency: these tests skip when it isn't installed.

    .venv/bin/pip install pyrtcm
    .venv/bin/python -m pytest tests/test_rtcm_pyrtcm.py

To also check frames recorded from a real caster (python -m smol_assist.capture):

    SMOL_ASSIST_RTCM_CAPTURE=/path/to/capture.rtcm3 .venv/bin/python -m pytest tests/test_rtcm_pyrtcm.py -v
"""

from __future__ import annotations

import collections
import os
import random
from pathlib import Path

import pytest

pyrtcm = pytest.importorskip("pyrtcm")
from pyrtcm.rtcmtypes_core import RTCM_DATA_FIELDS  # noqa: E402
from pyrtcm.rtcmtypes_get import RTCM_PAYLOADS_GET  # noqa: E402

from smol_assist import rinex_nav, rtcm  # noqa: E402
from smol_assist.fields import EPH_TABLES  # noqa: E402

from .helpers import FIXTURES  # noqa: E402

MESSAGES = (1019, 1020, 1042, 1044, 1045, 1046)
KIND = {"INT": "s", "UINT": "u", "BIT": "u", "SNT": "m"}
# Same quantity, different unit: pyrtcm gives BeiDou TGD in ns, our table in s.
UNIT = {"DF513": 1e-9, "DF514": 1e-9}


def their_fields(number: int) -> list[str]:
    """pyrtcm's data fields for a message, in order, without the number and reserved bits."""
    return [k for k in RTCM_PAYLOADS_GET[str(number)]
            if k != "DF002" and not k.startswith("DF001_")]


def their_bits(number: int) -> int:
    total = 0
    for k in RTCM_PAYLOADS_GET[str(number)]:
        total += int(k.split("_")[1]) if k.startswith("DF001_") else RTCM_DATA_FIELDS[k][1]
    return total


def their_integers(frame: bytes) -> tuple[int, list[int]]:
    """pyrtcm's decode of a frame, scaled values turned back into the transmitted integers."""
    msg = pyrtcm.RTCMReader.parse(frame)
    number = int(msg.identity)
    out = []
    for k in their_fields(number):
        value = getattr(msg, k)
        scale = RTCM_DATA_FIELDS[k][2]
        out.append(round(value / scale) if scale not in (0, 1) else int(value))
    return number, out


def our_integers(frame: bytes) -> tuple[int, list[int]]:
    payload = rtcm.Framer().feed(frame)[0]
    number, raw = rtcm.decode_fields(payload)
    return number, [raw[name] for name, _, _ in rtcm.LAYOUTS[number]]


def assert_same(frame: bytes) -> int:
    ours_n, ours = our_integers(frame)
    theirs_n, theirs = their_integers(frame)
    assert ours_n == theirs_n
    names = [n for n, _, _ in rtcm.LAYOUTS[ours_n]]
    diff = [(df, name, o, t) for df, name, o, t in zip(their_fields(ours_n), names, ours, theirs) if o != t]
    assert not diff, f"message {ours_n}: (DF, field, ours, pyrtcm) {diff}"
    return ours_n


# --- the layouts themselves --------------------------------------------------------------

@pytest.mark.parametrize("number", MESSAGES)
def test_layout_matches_pyrtcm(number):
    theirs = [(k, RTCM_DATA_FIELDS[k][1], KIND[RTCM_DATA_FIELDS[k][0]]) for k in their_fields(number)]
    ours = rtcm.LAYOUTS[number]
    assert len(ours) == len(theirs)
    for (df, width, kind), (name, our_width, our_kind) in zip(theirs, ours):
        assert (our_width, our_kind) == (width, kind), f"{number} {df} vs {name}"
    assert rtcm.DF[number] == [df for df, _, _ in theirs]
    assert 12 + sum(w for _, w, _ in ours) <= their_bits(number) < 12 + sum(w for _, w, _ in ours) + 8


@pytest.mark.parametrize("number", MESSAGES)
def test_scales_match_pyrtcm(number):
    table = EPH_TABLES[rtcm.SYSTEM_OF[number]]
    for df, (name, width, _) in zip(their_fields(number), rtcm.LAYOUTS[number]):
        field = table.get(name)
        their_scale = RTCM_DATA_FIELDS[df][2]
        if field is None or their_scale in (0, 1) or field.scale in (0, 1):
            continue
        assert field.bits == width, f"{number} {df} {name}"
        assert field.scale == pytest.approx(their_scale * UNIT.get(df, 1), rel=1e-12), f"{number} {df} {name}"


# --- frames ---------------------------------------------------------------------------------

def random_value(rng: random.Random, width: int, kind: str) -> int:
    if kind == "u":
        return rng.randrange(1 << width)
    limit = (1 << (width - 1)) - 1
    return rng.randint(-limit, limit) if kind == "m" else rng.randint(-limit - 1, limit)


@pytest.mark.parametrize("number", MESSAGES)
def test_random_frames_decode_the_same(number):
    rng = random.Random(number)
    for _ in range(200):
        values = {name: random_value(rng, width, kind) for name, width, kind in rtcm.LAYOUTS[number]}
        assert_same(rtcm.encode(number, values))


def test_rinex_records_decode_the_same():
    nf = rinex_nav.parse((FIXTURES / "BRDC00IGS_R_20263530000_01D_MN_part.rnx").read_text(), "x", 0)
    number_of = {"gps": 1019, "glo": 1020, "bds": 1042, "qzss": 1044}
    seen = collections.Counter()
    for e in nf.ephemerides:
        numbers = (1045, 1046) if e.system == "gal" else (number_of[e.system],)
        for number in numbers:
            seen[assert_same(rtcm.encode(number, {**e.fields, "sv": e.sv}))] += 1
    assert set(seen) >= {1019, 1020, 1042, 1046}


def capture_files() -> list[Path]:
    env = os.getenv("SMOL_ASSIST_RTCM_CAPTURE")
    files = [Path(p) for p in env.split(os.pathsep)] if env else []
    files += sorted((FIXTURES / "rtcm").glob("*.rtcm3"))
    return files


@pytest.mark.skipif(not capture_files(), reason="no captured frames (SMOL_ASSIST_RTCM_CAPTURE)")
@pytest.mark.parametrize("path", capture_files(), ids=lambda p: p.name)
def test_captured_frames_decode_the_same(path):
    framer = rtcm.Framer()
    counts = collections.Counter()
    for payload in framer.feed(path.read_bytes()):
        number = rtcm.message_type(payload)
        if number in rtcm.LAYOUTS:
            counts[assert_same(rtcm.frame(payload))] += 1
    print(f"{path.name}: {dict(sorted(counts.items()))}")
    assert counts and framer.crc_errors == 0
