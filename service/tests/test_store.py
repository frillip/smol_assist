"""The store and what feeds it: RINEX and RTCM decoding, orbits, merge rules, /assist building."""

from __future__ import annotations

import copy
import json
import math

import pytest

from smol_assist import assist, orbit, rinex_nav, rtcm
from smol_assist.fields import COMPARE, GPS_EPH, FieldError, sisa_index, to_int, ura_index
from smol_assist.records import Ephemeris, validity
from smol_assist.store import DISPUTED, JUMP, OK, Store

from .helpers import FIXTURES

PART = FIXTURES / "BRDC00IGS_R_20263530000_01D_MN_part.rnx"


def announcement(store):
    d = store.leap_detail
    return None if d is None else (d["dt_lsf"], d["wn_lsf"], d["dn"])


def parsed(name: str = PART.name, source: str = "rinex:part"):
    return rinex_nav.parse((FIXTURES / name).read_text(), source, 0)


def middle_time(records) -> int:
    refs = sorted(e.ref for e in records)
    return refs[len(refs) // 2]


# --- fields --------------------------------------------------------------------------------

def test_field_widths():
    assert to_int(GPS_EPH, "af0", -2.0 ** -31 * 2 ** 21) == -2 ** 21
    with pytest.raises(FieldError):
        to_int(GPS_EPH, "af0", 2.0 ** -31 * 2 ** 21)       # one past the 22-bit range
    assert ura_index(2.0) == 0 and ura_index(2.8) == 1 and ura_index(1e5) == 15
    assert sisa_index(3.12) == 107 and sisa_index(-1) == 255


# --- RINEX ---------------------------------------------------------------------------------

def test_rinex2_and_rinex3_agree_exactly():
    """Two writers, two formats, the same broadcasts: every compared integer equal."""
    v3 = {e.key: e for e in parsed("pair_gps_v3.rnx").ephemerides}
    v2 = {e.key: e for e in parsed("pair_gps_v2.26n").ephemerides}
    assert v3.keys() == v2.keys() and len(v3) == 3
    for key in v3:
        assert {k: v3[key].fields[k] for k in COMPARE["gps"]} == {k: v2[key].fields[k] for k in COMPARE["gps"]}


def test_rinex3_mixed_records_and_header():
    nf = parsed()
    systems = {e.system for e in nf.ephemerides}
    assert systems == {"gps", "gal", "bds", "qzss", "glo"}
    params = {(p.system, p.kind): p for p in nf.params}
    assert params[("gps", "utc")].fields == {"a0": 3, "a1": 4, "tot": 36, "wnt": 146, "dt_ls": 18,
                                             "dt_lsf": 18, "wn_lsf": 137, "dn": 7}
    assert params[("gps", "iono")].fields == {"alpha": [9, -2, -1, 2], "beta": [46, -8, -2, 13]}
    assert params[("gal", "time_offset")].fields == {"a0g": 130, "a1g": -13, "t0g": 144, "wn0g": 17}
    assert ("glo", "time_offset") not in params        # GLUT is zeros in IGS merged files
    assert ("bds", "utc") not in params                # and so is BDUT
    assert nf.leap_seconds == 18


def test_galileo_fnav_skipped_and_health_bits():
    text = (FIXTURES / "APO100USA_R_20263542100_01H_MN.rnx").read_text()
    nf = rinex_nav.parse(text, "apo", 0)
    gal = [e for e in nf.ephemerides if e.system == "gal"]
    assert gal and all(set(e.fields) >= {"e1b_hs", "e5b_dvs", "bgd_e1e5b", "iod_nav"} for e in gal)
    # Make the first Galileo record F/NAV (data sources 258: E5a, clock for E5a/E1): it is skipped.
    lines = text.splitlines(True)
    first = next(i for i, line in enumerate(lines) if line.startswith("E"))
    row = lines[first + 5]
    lines[first + 5] = row[:23] + f"{258.0:19.12E}" + row[42:]
    fnav = rinex_nav.parse("".join(lines), "apo", 0)
    assert fnav.skipped == {"gal not used": 1}
    assert len([e for e in fnav.ephemerides if e.system == "gal"]) == len(gal) - 1


def test_orbits_continue_between_records():
    """Successive records of a satellite agree to metres: decoding and orbit code together."""
    nf = parsed()
    by = {}
    for e in nf.ephemerides:
        by.setdefault((e.system, e.sv), []).append(e)
    checked = 0
    for (system, sv), records in by.items():
        records.sort(key=lambda e: e.ref)
        for a, b in zip(records, records[1:]):
            if 0 < b.ref - a.ref <= (1800 if system == "glo" else 7200):
                d = math.dist(orbit.position(a, b.ref), orbit.position(b, b.ref))
                assert d < 20, (system, sv, d)
                checked += 1
    assert checked >= 15
    geo = [e for e in nf.ephemerides if e.system == "bds" and e.sv == 1]
    r = math.dist(orbit.position(geo[0], geo[0].ref), (0, 0, 0))
    assert 42000e3 < r < 42300e3                     # geostationary radius


def test_validity_windows():
    assert validity("gps", 5, 10000, {"fit_interval": 0, "iodc": 1}) == (2800, 17200)
    assert validity("gps", 5, 10000, {"fit_interval": 1, "iodc": 240}) == (10000 - 14400, 10000 + 14400)
    assert validity("gal", 14, 0, {}) == (0, 7200) and validity("gal", 1, 0, {}) == (0, 14400)
    assert validity("bds", 1, 0, {}) == (-3600, 10800) and validity("bds", 25, 0, {}) == (-3600, 10800)
    assert validity("glo", 1, 0, {}) == (-1800, 1800)


# --- RTCM ----------------------------------------------------------------------------------

def test_crc_and_framer_resync():
    assert rtcm.crc24q(b"123456789") == 0xCDE703
    frame = rtcm.encode(1019, {"sv": 5, "e": 123})
    damaged = bytearray(frame)
    damaged[10] ^= 0xFF
    framer = rtcm.Framer()
    payloads = framer.feed(b"\x00\xd3\x00junk" + bytes(damaged) + frame[:20]) + framer.feed(frame[20:])
    assert len(payloads) == 1 and framer.crc_errors >= 1
    assert rtcm.decode_fields(payloads[0])[1]["e"] == 123


@pytest.mark.parametrize("system,number", [("gps", 1019), ("gal", 1046), ("bds", 1042), ("qzss", 1044)])
def test_rtcm_round_trip_matches_rinex(system, number):
    """A RINEX record encoded as RTCM and decoded again is the same record (layout self-consistency).

    This checks our own encoder against our own decoder, not the standard: the
    live check is the store's agreement count between NTRIP and RINEX.
    """
    nf = parsed()
    e = next(x for x in nf.ephemerides if x.system == system)
    frame = rtcm.encode(number, {**e.fields, "sv": e.sv})
    payload = rtcm.Framer().feed(frame)[0]
    n, records = rtcm.to_records(payload, "ntrip:TEST", e.ref + 600, 18)
    assert n == number
    got = records[0]
    assert got.key == e.key
    assert {k: got.fields[k] for k in COMPARE[system]} == {k: e.fields[k] for k in COMPARE[system]}


def test_rtcm_glonass_sign_magnitude_and_time_offset():
    nf = parsed()
    e = next(x for x in nf.ephemerides if x.system == "glo" and min(x.fields["x"], x.fields["vx"]) < 0)
    values = {**e.fields, "sv": e.sv, "_channel": e.fields["freq_channel"] + 7, "_extra": 1,
              "_na": 353, "_n4": 8, "_tau_c": -1234, "_tau_gps": -56}
    payload = rtcm.Framer().feed(rtcm.encode(1020, values))[0]
    _, records = rtcm.to_records(payload, "ntrip:TEST", e.ref + 60, 18)
    got, offset = records
    assert {k: got.fields[k] for k in COMPARE["glo"]} == {k: e.fields[k] for k in COMPARE["glo"]}
    assert got.key == e.key
    assert offset.kind == "time_offset" and offset.fields["tau_c"] == -1234 and offset.fields["tau_gps"] == -56


def test_rtcm_toe_near_week_boundary():
    """toe from a stream is placed in the week that puts it nearest now."""
    nf = parsed()
    e = next(x for x in nf.ephemerides if x.system == "gps")
    payload = rtcm.Framer().feed(rtcm.encode(1019, {**e.fields, "sv": e.sv}))[0]
    for offset in (-3 * 3600, 3 * 3600):
        assert rtcm.to_records(payload, "ntrip:T", e.ref + offset, 18)[1][0].ref == e.ref


# --- store ---------------------------------------------------------------------------------

def store_with_part():
    nf = parsed()
    now = middle_time(nf.ephemerides)
    s = Store()
    s.add_many(nf.params + nf.ephemerides, now)
    return s, nf, now


def test_second_source_confirms():
    s, nf, now = store_with_part()
    e = copy.deepcopy(next(x for x in nf.ephemerides if x.system == "gal"))
    e.source = "ntrip:BCEP00BKG0"
    assert s.add_ephemeris(e, now) == "confirmed"
    assert s.entries[e.key].status == OK and len(s.entries[e.key].classes) == 2
    assert s.agreement == {"ntrip:BCEP00BKG0|rinex": {"exact": 1, "within_1lsb": 0, "disputed": 0}}
    e2 = copy.deepcopy(e)
    assert s.add_ephemeris(e2, now) == "duplicate"


def test_disagreement_withholds_the_record():
    s, nf, now = store_with_part()
    e = copy.deepcopy(next(x for x in nf.ephemerides if x.system == "gps"))
    e.source = "ntrip:BCEP00BKG0"
    e.fields["m0"] += 2
    assert s.add_ephemeris(e, now) == DISPUTED
    assert s.entries[e.key].status == DISPUTED
    assert all(en.eph.key != e.key for en in s.serve("gps", e.ref, 0))


def test_one_lsb_is_tolerated():
    s, nf, now = store_with_part()
    e = copy.deepcopy(next(x for x in nf.ephemerides if x.system == "bds"))
    e.source = "ntrip:BCEP00BKG0"
    e.fields["crs"] += 1
    assert s.add_ephemeris(e, now) == "confirmed"
    assert s.agreement["ntrip:BCEP00BKG0|rinex"]["within_1lsb"] == 1


def test_jump_held_until_confirmed():
    s, nf, now = store_with_part()
    gps = sorted((x for x in nf.ephemerides if x.system == "gps"), key=lambda x: x.ref)
    newest = gps[-1]
    fake = Ephemeris("gps", newest.sv, newest.ref + 7200, {**newest.fields, "m0": newest.fields["m0"] + 10 ** 6},
                     now, "ntrip:BCEP00BKG0", iod=newest.iod + 1)
    assert s.add_ephemeris(fake, now) == JUMP
    assert s.entries[fake.key].status == JUMP
    twin = copy.deepcopy(fake)
    twin.source = "rinex:other"
    assert s.add_ephemeris(twin, now) == "confirmed"
    assert s.entries[fake.key].status == OK


def test_implausible_refused():
    s = Store()
    e = Ephemeris("gps", 1, 0, {**{k: 0 for k in GPS_EPH}, "sqrt_a": 100 * 2 ** 19}, 0, "ntrip:X", 1)
    assert s.add_ephemeris(e, 0) == "refused" and not s.entries


def test_serve_picks_newest_valid_and_respects_margin():
    s, nf, now = store_with_part()
    for system in ("gps", "gal", "bds", "glo", "qzss"):
        for entry in s.serve(system, now, 900):
            assert entry.valid_from <= now <= entry.valid_until - 900
            older = [en for en in s.entries.values() if en.eph.system == system and en.eph.sv == entry.eph.sv
                     and en.valid_from <= now <= en.valid_until - 900]
            assert entry.eph.ref == max(en.eph.ref for en in older)


def test_snapshot_round_trip_and_leap_fill():
    s, nf, now = store_with_part()
    v2 = parsed("pair_gps_v2.26n")
    utc = next(p for p in v2.params if p.kind == "utc")
    assert utc.fields["dt_lsf"] is None
    s2 = Store.from_json(json.loads(json.dumps(s.to_json())))
    assert s2.entries.keys() == s.entries.keys() and announcement(s2) == (18, 137, 7)
    s2.params[("gps", "utc")] = utc
    filled = s2.param("gps", "utc", utc.valid_from + 3600, 0)
    assert filled.fields["dt_lsf"] == 18 and filled.fields["dn"] == 7


def test_station_file_without_announcement_does_not_invent_one():
    """A RINEX 3 LEAP SECONDS line with ΔtLS alone gives no WN_LSF/DN (seen on live data, 2026-12-21)."""
    text = PART.read_text().replace("    18    18  1929     7    ", "    18                      ")
    bare = rinex_nav.parse(text, "rinex:station", 0)
    utc = next(p for p in bare.params if p.system == "gps" and p.kind == "utc")
    assert utc.fields["dt_ls"] == 18
    assert (utc.fields["dt_lsf"], utc.fields["wn_lsf"], utc.fields["dn"]) == (None, None, None)
    s, nf, now = store_with_part()                           # holds the full announcement
    s.add_param(utc, utc.valid_from)                         # newer file, bare line
    assert announcement(s) == (18, 137, 7)
    s.params[("gps", "utc")] = utc
    served = s.param("gps", "utc", utc.valid_from + 3600, 0)
    assert (served.fields["wn_lsf"], served.fields["dn"]) == (137, 7)
    alone = Store()
    alone.add_param(utc, utc.valid_from)
    assert alone.leap_detail is None
    assert alone.param("gps", "utc", utc.valid_from + 3600, 0).fields["wn_lsf"] is None


def test_bds_utc_announcement_in_bdt():
    text = PART.read_text().replace(
        "BDUT  0.0000000000D+00 0.000000000D+00 517985 1093",
        "BDUT  9.3132257462D-10 0.000000000D+00 517985 1093")
    bds = [p for p in rinex_nav.parse(text, "x", 0).params if p.system == "bds" and p.kind == "utc"]
    f = bds[0].fields
    assert (f["dt_ls"], f["dt_lsf"], f["wn_lsf"], f["dn"]) == (4, 4, (1929 - 1356) % 256, 6)


# --- /assist building -----------------------------------------------------------------------

def test_query_parsing():
    q = assist.parse_query({"gnss": "gal,gps", "lat": "51.18", "lon": "-1.83", "content": "fields"})
    assert q.gnss == ("gps", "gal") and q.lat_prec == 2 and q.lon_prec == 2 and q.mask == -5.0
    for args, code in [({"gnss": "gps,foo"}, "invalid_gnss"), ({"lat": "1"}, "incomplete_coordinates"),
                       ({"lat": "91", "lon": "0"}, "invalid_lat"), ({"prec": "2"}, "prec_without_position"),
                       ({"lat": "1", "lon": "1", "mask": "45"}, "invalid_mask"),
                       ({"content": "frames"}, "invalid_content"), ({"content": "both"}, "invalid_content"),
                       ({"format": "ubx", "content": "fields,ubx"}, "invalid_content")]:
        with pytest.raises(assist.RequestError) as info:
            assist.parse_query(args)
        assert info.value.code == code


def test_content_lists():
    assert assist.parse_query({}).content == ("fields",)
    assert assist.parse_query({"content": "ubx,fields"}).content == ("fields", "ubx")
    assert assist.parse_query({"format": "ubx"}).content == ("ubx",)


def test_build_filters_by_visibility_and_sets_expiry():
    s, nf, now = store_with_part()
    everything = assist.build(s, assist.parse_query({"content": "fields"}), now)
    here = assist.build(s, assist.parse_query({"lat": "51.2", "lon": "-1.8", "content": "fields"}), now)
    total = sum(len(b.get("ephemeris", [])) for b in everything["gnss"].values())
    local = sum(len(b.get("ephemeris", [])) for b in here["gnss"].values())
    assert 0 < local <= total
    assert here["location"]["radius_m"] > 0 and here["mask_deg"] == -5.0
    assert everything["generated"] + 900 <= everything["refresh_after"] <= everything["generated"] + 7200
    assert everything["gnss"]["gps"]["utc"]["dt_ls"] == 18
    record = everything["gnss"]["gps"]["ephemeris"][0]
    assert {"sv", "valid_from", "valid_until", "source", "confirmed", "sqrt_a"} <= set(record)
    assert everything["gnss"]["navic"] == {"ephemeris": []}


def test_build_not_ready_when_nothing_valid():
    s, nf, now = store_with_part()
    with pytest.raises(assist.RequestError) as info:
        assist.build(s, assist.parse_query({"content": "fields"}), now + 30 * 86400)
    assert info.value.status == 503
