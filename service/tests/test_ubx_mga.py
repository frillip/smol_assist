"""The UBX-MGA encoder: layouts, packing, refusals, and what /assist serves from it."""

from __future__ import annotations

import base64
import copy
import struct

import pytest

from smol_assist import assist, rinex_nav, rtcm, ubx_mga
from smol_assist.records import Param
from smol_assist.store import Store

from .helpers import FIXTURES

PART = FIXTURES / "BRDC00IGS_R_20263530000_01D_MN_part.rnx"
NF = rinex_nav.parse(PART.read_text(), "rinex:part", 0)
NOW = sorted(e.ref for e in NF.ephemerides)[len(NF.ephemerides) // 2]


def test_checksum_known_frame():
    assert ubx_mga.frame(0x08, b"", cls=0x06) == bytes.fromhex("b562060800000e30")     # CFG-RATE poll


@pytest.mark.parametrize("layout", [*ubx_mga.EPHEMERIS.values(), *ubx_mga.PARAMETERS.values()])
def test_layouts_fit_and_do_not_overlap(layout):
    _, length, fields = layout
    used = set()
    for offset, code, _ in fields:
        span = set(range(offset, offset + struct.calcsize("<" + code)))
        assert offset >= 2 and max(span) < length and not span & used
        used |= span


@pytest.mark.parametrize("system", ["gps", "gal", "bds", "qzss"])
def test_ephemeris_round_trip(system):
    e = next(x for x in NF.ephemerides if x.system == system)
    frame = ubx_mga.ephemeris(system, e.sv, e.fields)
    assert frame[:4] == bytes((0xB5, 0x62, 0x13, ubx_mga.MSG_ID[system]))
    assert len(frame) == 8 + ubx_mga.EPHEMERIS[system][1]
    got_system, kind, fields = ubx_mga.decode(frame)
    assert (got_system, kind, fields.pop("sv")) == (system, "ephemeris", e.sv)
    assert fields == {k: e.fields[k] for k in fields}


def glonass_from_stream():
    """A GLONASS record as RTCM 1020 delivers it (FT, M, E, l_n present), negative values included."""
    e = next(x for x in NF.ephemerides if x.system == "glo" and min(x.fields["x"], x.fields["vx"]) < 0)
    values = {**e.fields, "sv": e.sv, "_channel": e.fields["freq_channel"] + 7, "ft": 3, "m": 1,
              "delta_tau_n": -2, "gamma_n": -5, "tau_n": -12345}
    payload = rtcm.Framer().feed(rtcm.encode(1020, values))[0]
    return rtcm.to_records(payload, "ntrip:A", e.ref + 60, 18)[1][0]


def test_glonass_two_complement_and_health():
    g = glonass_from_stream()
    _, _, fields = ubx_mga.decode(ubx_mga.ephemeris("glo", g.sv, g.fields))
    for k in ("x", "y", "z", "vx", "vy", "vz", "ax", "ay", "az", "gamma_n", "tau_n", "delta_tau_n", "freq_channel"):
        assert fields[k] == g.fields[k]
    assert fields["tau_n"] == -12345 and fields["B"] == g.fields["bn"]
    sick = {**g.fields, "ln": 1}
    assert ubx_mga.decode(ubx_mga.ephemeris("glo", g.sv, sick))[2]["B"] & 4


def test_refusals():
    e = next(x for x in NF.ephemerides if x.system == "gps")
    with pytest.raises(ubx_mga.EncodeError, match="no health"):
        ubx_mga.ephemeris("gps", e.sv, {k: v for k, v in e.fields.items() if k != "health"})
    with pytest.raises(ubx_mga.EncodeError, match="does not fit"):
        ubx_mga.ephemeris("gps", e.sv, {**e.fields, "iodc": 70000})
    glo_rinex = next(x for x in NF.ephemerides if x.system == "glo")
    with pytest.raises(ubx_mga.EncodeError, match="no ft"):                   # RINEX has no FT
        ubx_mga.ephemeris("glo", glo_rinex.sv, glo_rinex.fields)


def test_parameters():
    utc = {"a0": 3, "a1": 4, "dt_ls": 18, "tot": 36, "wnt": 146, "dt_lsf": 18, "wn_lsf": 137, "dn": 7}
    _, kind, back = ubx_mga.decode(ubx_mga.parameters("gps", "utc", utc))
    assert kind == "utc" and back == utc
    with pytest.raises(ubx_mga.EncodeError, match="no dt_lsf"):               # never a guessed announcement
        ubx_mga.parameters("gps", "utc", {**utc, "dt_lsf": None})
    iono = {"alpha": [9, -2, -1, 2], "beta": [46, -8, -2, 13]}
    assert ubx_mga.decode(ubx_mga.parameters("bds", "iono", iono))[2]["beta1"] == -8
    assert ubx_mga.parameters("qzss", "utc", utc) is None                     # no MGA message for it
    with pytest.raises(ubx_mga.EncodeError, match="not valid"):
        ubx_mga.parameters("gal", "time_offset", {"a0g": -1, "a1g": -1, "t0g": 255, "wn0g": 63})


@pytest.mark.parametrize("tau_c,expected", [(15, 1), (8, 1), (7, 0), (-8, -1), (-24, -2), (-7, 0), (160, 10)])
def test_glonass_tau_c_rescaled_with_rounding(tau_c, expected):
    frame = ubx_mga.parameters("glo", "time_offset", {"na": 353, "tau_c": tau_c, "tau_gps": -56})
    fields = ubx_mga.decode(frame)[2]
    assert fields["tau_c27"] == expected and fields["tau_gps"] == -56 and fields["b1"] == fields["b2"] == 0


def test_time_and_position():
    frame = ubx_mga.time_utc(1797869642.25, 0.5, 18)
    cls, msg_id, payload = next(ubx_mga.frames_in(frame))
    assert (cls, msg_id, len(payload)) == (0x13, 0x40, 24)
    t = struct.unpack("<BBBbHBBBBBBIHHI", payload)
    assert t[0] == 0x10 and t[3] == 18 and t[4:10] == (2026, 12, 21, 16, 14, 2) and t[11] == 250_000_000
    assert (t[12], t[14]) == (0, 500_000_000)
    assert ubx_mga.time_utc(0, 1)[9] == 0x80                                  # leap unknown: -128
    _, _, pos = next(ubx_mga.frames_in(ubx_mga.pos_llh(51.178860, -1.826176, 149.0, 5000.0)))
    assert struct.unpack("<BBHiiiI", pos) == (1, 0, 0, 511788600, -18261760, 14900, 500000)


def test_ack_parsing():
    payload = bytes((1, 0, 0, 0x00, 1, 0, 5, 0))
    found = list(ubx_mga.frames_in(b"junk" + ubx_mga.frame(0x60, payload) + b"\xb5"))
    assert ubx_mga.ack(found[0][2]) == {"accepted": True, "info": 0, "msg_id": 0, "start": bytes((1, 0, 5, 0))}


# --- served by /assist ------------------------------------------------------------------------

def store():
    s = Store()
    s.add_many(copy.deepcopy(NF.params + NF.ephemerides), NOW)
    g = glonass_from_stream()
    g.sv, g.ref, g.fields["tb"] = 24, NOW, ((NOW + 3 * 3600) % 86400) // 900     # valid now, no RINEX twin
    s.add_ephemeris(g, NOW)
    s.add_param(Param("glo", "time_offset", {"na": 353, "tau_c": -1234, "tau_gps": -56, "n4": 8},
                      NOW - 3600, NOW + 86400, NOW, "ntrip:A", NOW), NOW)
    s.add_param(Param("qzss", "utc", {"a0": 1, "a1": 0, "dt_ls": 18, "tot": 36, "wnt": 146, "dt_lsf": 18,
                                      "wn_lsf": 137, "dn": 7}, NOW - 3600, NOW + 86400, NOW, "rinex:x", NOW), NOW)
    return s


def test_ubx_only_records_are_minimal_and_decode_to_the_fields():
    s = store()
    both = assist.build(s, assist.parse_query({"content": "fields,ubx"}), NOW)
    only = assist.build(s, assist.parse_query({"content": "ubx"}), NOW)
    for name, block in only["gnss"].items():
        for record in block.get("ephemeris", []):
            assert set(record) == {"sv", "valid_from", "valid_until", "ubx"}
            system, kind, fields = ubx_mga.decode(base64.b64decode(record["ubx"]))
            full = next(r for r in both["gnss"][name]["ephemeris"]
                        if r["sv"] == record["sv"] and r["valid_from"] == record["valid_from"])
            assert system == name and all(full[k] == v for k, v in fields.items() if k not in ("sv", "B"))
    assert only["gnss"]["glo"]["ephemeris"]                                  # the stream's record
    assert set(only["gnss"]["glo"]["time_offset"]) == {"valid_from", "valid_until", "ubx"}
    assert "utc" not in only["gnss"]["qzss"]                                 # no MGA message: left out
    assert both["gnss"]["qzss"]["utc"]["ubx"] is None                        # ...but the fields stay


def test_format_ubx_is_the_frames_with_parameters_first():
    s = store()
    raw = assist.build(s, assist.parse_query({"format": "ubx"}), NOW)["ubx"]
    frames = list(ubx_mga.frames_in(raw))
    kinds = [ubx_mga.decode(ubx_mga.frame(i, p))[1] for _, i, p in frames]
    first_eph = kinds.index("ephemeris")
    assert first_eph > 0 and "ephemeris" not in kinds[:first_eph] and set(kinds[first_eph:]) == {"ephemeris"}
    only = assist.build(s, assist.parse_query({"content": "ubx"}), NOW)
    count = sum(len(b.get("ephemeris", [])) for b in only["gnss"].values())
    assert len(frames) == first_eph + count
