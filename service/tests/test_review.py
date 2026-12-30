"""Regression tests for the adversarial review of 2026-12-21, one group per finding.

Each test states the failure it guards against. Records come from the day-353
fixture (RINEX) and are re-sent as if from streams where a test needs that.
"""

from __future__ import annotations

import copy
import itertools
import json
import threading

import pytest

from smol_assist import assist, ingest as ing, rinex_nav, rtcm
from smol_assist import gnsstime as gt
from smol_assist.records import Param
from smol_assist.store import DISPUTED, JUMP, OK, Store

from .helpers import FIXTURES

PART = FIXTURES / "BRDC00IGS_R_20263530000_01D_MN_part.rnx"
NF = rinex_nav.parse(PART.read_text(), "rinex:part", 0)


def first(system, sv=None):
    e = next(x for x in NF.ephemerides if x.system == system and (sv is None or x.sv == sv))
    return copy.deepcopy(e)


def as_source(e, source, **changes):
    e = copy.deepcopy(e)
    e.source = source
    e.fields.update(changes)
    return e


def outcome_in_every_order(records, now):
    """(status, served fields, window) for the record, for every order of delivery."""
    results = set()
    for order in itertools.permutations(records):
        s = Store()
        for r in order:
            s.add_ephemeris(copy.deepcopy(r), now)
        entry = s.entries[records[0].key]
        results.add((entry.status, json.dumps(entry.eph.fields, sort_keys=True),
                     entry.valid_from, entry.valid_until))
    return results


# --- 1, 2: health, fit interval, accuracy ---------------------------------------------------

@pytest.mark.parametrize("field,value", [("health", 1), ("fit_interval", 1), ("iodc", 999)])
def test_discrete_disagreement_disputes_in_any_order(field, value):
    """Was: the first delivery's health or fit flag kept, the record confirmed anyway, and
    a 4 h or 6 h window depending on which arrived first (G08)."""
    e = first("gps")
    a, b = as_source(e, "ntrip:A"), as_source(e, "ntrip:B", **{field: value})
    results = outcome_in_every_order([a, b], e.ref)
    assert {r[0] for r in results} == {DISPUTED}


def test_accuracy_worst_wins_in_any_order():
    e = first("gps")
    a, b = as_source(e, "ntrip:A", ura=0), as_source(e, "rinex:x", ura=3)
    results = outcome_in_every_order([a, b], e.ref)
    assert len(results) == 1
    status, fields, _, _ = results.pop()
    assert status == OK and json.loads(fields)["ura"] == 3


def test_majority_of_classes_outvotes_one_dissenter_in_any_order():
    e = first("gal")
    good = [as_source(e, "ntrip:A"), as_source(e, "ntrip:B")]
    bad = as_source(e, "rinex:x", af0=e.fields["af0"] + 3)
    results = outcome_in_every_order(good + [bad], e.ref)
    assert len(results) == 1
    status, fields, _, _ = results.pop()
    assert status == OK and json.loads(fields)["af0"] == e.fields["af0"]


def test_two_lone_versions_stay_disputed():
    e = first("gal")
    results = outcome_in_every_order([as_source(e, "ntrip:A"), as_source(e, "ntrip:B", af0=e.fields["af0"] + 1)],
                                     e.ref)
    assert {r[0] for r in results} == {DISPUTED}


def test_tolerance_does_not_chain():
    """A within 1 LSB of C and C of B, A and B 2 apart: never one version."""
    e = first("gal")
    v = e.fields["af0"]
    records = [as_source(e, "rinex:a", af0=v), as_source(e, "rinex:b", af0=v + 2),
               as_source(e, "rinex:c", af0=v + 1)]
    assert {r[0] for r in outcome_in_every_order(records, e.ref)} == {DISPUTED}


def test_whole_day_is_order_independent():
    import random
    nf = rinex_nav.parse(PART.read_text(), "rinex:part", 0)
    now = sorted(e.ref for e in nf.ephemerides)[len(nf.ephemerides) // 2]
    records = nf.ephemerides + [as_source(e, "ntrip:A") for e in nf.ephemerides[::3]]

    def build(order):
        s = Store()
        s.add_many(copy.deepcopy(order), now)
        return {k: (en.status, en.eph.fields, en.valid_until) for k, en in s.entries.items()}

    reference = build(records)
    for seed in range(3):
        shuffled = list(records)
        random.Random(seed).shuffle(shuffled)
        assert build(shuffled) == reference


def test_store_does_not_change_callers_records():
    e, other = first("gps"), as_source(first("gps"), "ntrip:A", ura=5)
    before = copy.deepcopy(e.fields)
    s = Store()
    s.add_ephemeris(e, e.ref)
    s.add_ephemeris(other, e.ref)
    assert e.fields == before


# --- 7: tolerance -----------------------------------------------------------------------------

def test_streams_must_agree_exactly():
    e = first("bds")
    results = outcome_in_every_order([as_source(e, "ntrip:A"), as_source(e, "ntrip:B", m0=e.fields["m0"] + 1)],
                                     e.ref)
    assert {r[0] for r in results} == {DISPUTED}


def test_one_lsb_only_against_rinex_and_only_for_coefficients():
    e = first("bds")
    ok = outcome_in_every_order([e, as_source(e, "ntrip:A", m0=e.fields["m0"] + 1)], e.ref)
    assert {r[0] for r in ok} == {OK}
    toc = outcome_in_every_order([e, as_source(e, "ntrip:A", toc=e.fields["toc"] + 1)], e.ref)
    assert {r[0] for r in toc} == {DISPUTED}


# --- 8: a source changing its own record ------------------------------------------------------

def test_same_source_change_is_caught():
    e = first("gps")
    s = Store()
    assert s.add_ephemeris(as_source(e, "ntrip:A"), e.ref) == "new"
    assert s.add_ephemeris(as_source(e, "ntrip:A"), e.ref) == "duplicate"
    assert s.add_ephemeris(as_source(e, "ntrip:A", health=63), e.ref) == DISPUTED
    assert "changed" in s.entries[e.key].note or s.entries[e.key].status == DISPUTED


# --- 9: equal reference times -------------------------------------------------------------------

def test_equal_ref_prefers_confirmed_then_newest():
    e = first("gal")
    s = Store()
    older = as_source(e, "ntrip:A")
    older.iod, older.fields["iod_nav"], older.received = 1, 1, 100
    newer = as_source(e, "ntrip:A")
    newer.iod, newer.fields["iod_nav"], newer.received = 2, 2, 200
    for order in ((older, newer), (newer, older)):
        s = Store()
        for r in order:
            s.add_ephemeris(copy.deepcopy(r), e.ref)
        assert [en.eph.iod for en in s.serve("gal", e.ref, 0) if en.eph.sv == e.sv] == [2]
        s.add_ephemeris(as_source(older, "rinex:x"), e.ref)                # older one confirmed
        assert [en.eph.iod for en in s.serve("gal", e.ref, 0) if en.eph.sv == e.sv] == [1]


# --- 3: week and calendar -------------------------------------------------------------------------

def frame(number, e):
    return rtcm.Framer().feed(rtcm.encode(number, {**e.fields, "sv": e.sv}))[0]


def test_rtcm_week_must_match():
    """Was: toe placed nearest now whatever week the message carried."""
    e = first("gps")
    rtcm.to_records(frame(1019, e), "ntrip:A", e.ref + 600, 18)                 # as broadcast: fine
    stale = copy.deepcopy(e)
    stale.fields["week"] = (e.fields["week"] - 1) % 1024                       # last week's message
    with pytest.raises(ValueError, match="week"):
        rtcm.to_records(frame(1019, stale), "ntrip:A", e.ref + 600, 18)


def test_rtcm_week_boundary_allowed():
    """A message sent on Saturday night may carry a toe in the next week, and the reverse."""
    e = first("gps")
    week, sow = gt.gpst_week_sow(e.ref, 18)
    ref = gt.gpst_to_unix(week + 1, 1792, 18)                    # Sunday 00:29:52 of the next week
    e.fields["toe"], e.fields["toc"], e.fields["week"] = 112, 112, week % 1024
    _, records = rtcm.to_records(frame(1019, e), "ntrip:A", ref - 3600, 18)
    assert records[0].ref == ref
    e.fields["week"] = (week + 2) % 1024
    with pytest.raises(ValueError, match="week"):
        rtcm.to_records(frame(1019, e), "ntrip:A", ref - 3600, 18)


def test_rtcm_glonass_day_must_match():
    e = first("glo")
    values = {**e.fields, "sv": e.sv, "_channel": e.fields["freq_channel"] + 7}
    day = (e.ref - rtcm.GLONASS_EPOCH_1996) // 86400 % 1461 + 1
    for nt, fine in ((0, True), (day, True), ((day + 5 - 1) % 1461 + 1, False)):
        payload = rtcm.Framer().feed(rtcm.encode(1020, {**values, "nt": nt}))[0]
        if fine:
            rtcm.to_records(payload, "ntrip:A", e.ref + 60, 18)
        else:
            with pytest.raises(ValueError, match="NT"):
                rtcm.to_records(payload, "ntrip:A", e.ref + 60, 18)


# --- 4: leap state ---------------------------------------------------------------------------------

def utc(ref, dt_ls, received, announcement=(18, 137, 7), until=None):
    dt_lsf, wn_lsf, dn = announcement
    return Param("gps", "utc", {"a0": 0, "a1": 0, "tot": 0, "wnt": 0, "dt_ls": dt_ls, "dt_lsf": dt_lsf,
                                "wn_lsf": wn_lsf, "dn": dn}, ref - 3600, until or ref + 3600, received,
                 "rinex:x", ref)


def test_older_parameters_cannot_change_leap_state():
    s = Store()
    assert s.add_param(utc(10_000, 18, 1), 10_000)
    assert not s.add_param(utc(5_000, 17, 2, (17, 1, 1)), 6_000)     # older: refused, changes nothing
    assert s.leap == 18 and s.leap_detail["wn_lsf"] == 137


def test_leap_announcement_lapses():
    s = Store()
    s.add_param(utc(10_000, 18, 1, until=12_000), 10_000)
    bare = utc(20_000, 18, 2, (None, None, None), until=90_000)
    s.add_param(bare, 20_000)
    assert s.param("gps", "utc", 20_000, 0).fields["wn_lsf"] is None    # the announcement's set lapsed
    s.prune(20_000)
    assert s.leap_detail is None


# --- 5: snapshot under the lock -------------------------------------------------------------------

def test_snapshot_serialised_while_locked(tmp_path, monkeypatch):
    i = ing.Ingest(tmp_path, None)
    seen = {}
    real = ing.snapshot_text

    def check(payload):
        seen["locked"] = i.lock.locked()
        return real(payload)

    monkeypatch.setattr(ing, "snapshot_text", check)
    i.write(0)
    assert seen == {"locked": True}


def test_snapshot_survives_concurrent_changes(tmp_path):
    i = ing.Ingest(tmp_path, None)
    stop = threading.Event()
    e = first("gps")

    def churn():
        n = 0
        while not stop.is_set():
            with i.lock:
                i.store.add_ephemeris(as_source(e, f"ntrip:M{n % 50}", ura=n % 16), e.ref)
                i.store.agreement[f"x{n % 100}"] = {"exact": n}
            n += 1

    t = threading.Thread(target=churn)
    t.start()
    try:
        for _ in range(50):
            i.write(e.ref)
    finally:
        stop.set()
        t.join()
    assert json.loads((tmp_path / "store.json").read_text())["version"]


# --- 6: disputes reach clients at once ------------------------------------------------------------

def test_dispute_marks_snapshot_dirty(tmp_path, monkeypatch):
    i = ing.Ingest(tmp_path, None)
    e = first("gps")
    i.store.add_ephemeris(as_source(e, "ntrip:A"), e.ref)
    i.dirty = False
    monkeypatch.setattr(ing.time, "time", lambda: e.ref + 60)
    bad = as_source(e, "ntrip:B", m0=e.fields["m0"] + 5)
    i._frames("B", rtcm.Framer(), rtcm.encode(1019, {**bad.fields, "sv": bad.sv}))
    assert i.store.entries[e.key].status == DISPUTED and i.dirty


# --- 10, 11, 12: expires, margin, parameters --------------------------------------------------------

def store_now():
    s = Store()
    s.add_many(copy.deepcopy(NF.params + NF.ephemerides), 0)
    now = sorted(e.ref for e in NF.ephemerides)[len(NF.ephemerides) // 2]
    return s, now


def test_expires_counts_only_healthy():
    s, now = store_now()
    q = assist.parse_query({"content": "fields", "gnss": "gps"})
    served = s.serve("gps", now, assist.MARGIN)
    if len(served) < 4:
        pytest.skip("fixture has fewer than four GPS satellites at this time")
    for entry in served[: len(served) - 3]:          # leave three healthy
        entry.eph.fields["health"] = 1
    assert assist.build(s, q, now)["expires"] == now


def test_cached_response_keeps_the_margin():
    s, now = store_now()
    q = assist.parse_query({"content": "fields", "gnss": "gal"})
    entry = s.serve("gal", now, assist.MARGIN)[0]
    t = entry.valid_until - assist.MARGIN - 30       # 15.5 min left: fine now, not in 60 s
    sv = lambda body: [r["sv"] for r in body["gnss"]["gal"]["ephemeris"]]
    assert entry.eph.sv in sv(assist.build(s, q, t))
    assert entry.eph.sv not in sv(assist.build(s, q, t, cache_s=60))


def test_parameters_only_expire_with_the_parameters():
    s, now = store_now()
    q = assist.parse_query({"content": "fields", "include": "iono,utc"})
    body = assist.build(s, q, now)
    ends = [b[k]["valid_until"] for b in body["gnss"].values() for k in ("iono", "utc", "time_offset") if k in b]
    assert ends and body["expires"] == min(ends) > now


# --- 13: jump horizon per system --------------------------------------------------------------------

def test_glonass_jump_check_horizon_is_short():
    e = first("glo")
    s = Store()
    s.add_ephemeris(as_source(e, "ntrip:A"), e.ref)
    far = as_source(e, "ntrip:A", x=e.fields["x"] + 20000)              # ~10 km away
    far.ref = e.ref + 5 * 3600                                          # beyond GLONASS's 4 h
    far.fields["tb"] = (e.fields["tb"] + 20) % 96
    assert s.add_ephemeris(far, far.ref) == "new"
    near = as_source(e, "ntrip:A", x=e.fields["x"] + 20000)
    near.ref = e.ref + 3 * 3600
    near.fields["tb"] = (e.fields["tb"] + 12) % 96
    assert s.add_ephemeris(near, near.ref) == JUMP


def test_new_snapshot_bypasses_the_response_cache(tmp_path, monkeypatch):
    """Was: a cached response kept serving a record for up to 60 s after a dispute."""
    import time as _time
    from smol_assist.app import create_app
    from smol_assist.store import write_snapshot
    s, now = store_now()
    write_snapshot(tmp_path, s.to_json({"generated": now, "status": {}}))
    monkeypatch.setattr(_time, "time", lambda: now + 5)
    client = create_app(str(tmp_path)).test_client()
    url = "/smol/assist/api/v1/assist?content=fields&gnss=gal"
    served = lambda: {(r["sv"], r["valid_from"]) for r in client.get(url).get_json()["gnss"]["gal"]["ephemeris"]}
    before = served()
    victim = s.serve("gal", now + 5, assist.MARGIN)[0]
    rival = copy.deepcopy(victim.eph)                 # a stream that disagrees: disputed
    rival.source, rival.fields = "ntrip:RIVAL", {**victim.eph.fields, "af0": victim.eph.fields["af0"] + 5}
    assert s.add_ephemeris(rival, now + 5) == DISPUTED
    write_snapshot(tmp_path, s.to_json({"generated": now + 10, "status": {}}))
    monkeypatch.setattr(_time, "time", lambda: now + 15)
    after = served()                                  # 10 s later: inside the cache's 60 s
    record = (victim.eph.sv, victim.valid_from)
    assert record in before and record not in after


# --- dsPIC session's review of a live response, 2026-12-21 ---------------------------------

def test_expires_capped_at_the_look_ahead_and_counted_at_5_degrees():
    s, now = store_now()
    for mask in ("-5", "-10"):
        q = assist.parse_query({"content": "fields", "lat": "51.2", "lon": "-1.8", "mask": mask})
        body = assist.build(s, q, now)
        assert now <= body["expires"] <= now + assist.LOOK_AHEAD[-1]


def test_beidou_geo_kept_for_the_last_minutes_of_the_hour():
    """Was: GEO windows of +-1 h with toe on the hour, so no GEO for 16 min each hour."""
    e = next(x for x in NF.ephemerides if x.system == "bds" and x.sv <= 5)
    s = Store()
    s.add_ephemeris(copy.deepcopy(e), e.ref)
    assert [en.eph.sv for en in s.serve("bds", e.ref + 3300, assist.MARGIN)] == [e.sv]   # toe + 55 min


def test_parameter_sources_named():
    s, now = store_now()
    data = assist.build(s, assist.parse_query({"content": "ubx"}), now)["data"]
    assert any(p.startswith("gps utc: rinex") for p in data["parameters"])


# --- adversarial review, 2026-12-29 (patch B: items 1, 2, 3, 6) -----------------------------

def _gps_record():
    return copy.deepcopy(next(e for e in NF.ephemerides if e.system == "gps"))


def _outcome(s, key):
    entry = s.entries[key]
    return (entry.status, tuple(sorted(entry.eph.fields.items())), (entry.valid_from, entry.valid_until),
            tuple(sorted((tuple(v.sources), tuple(sorted(v.fields.items()))) for v in entry.variants)),
            tuple(entry.ambiguous))


@pytest.mark.parametrize("rinex_af0,want", [
    (1, DISPUTED),      # within 1 LSB of both streams: votes for neither, they stay disputed
    (0, OK),            # agrees with stream A only: A outvotes B
])
def test_arrival_order_changes_nothing(rinex_af0, want):
    """Item 1. Was: the RINEX record joined whichever stream's version came first, so the
    served af0 depended on the order of arrival."""
    e = _gps_record()
    deliveries = [as_source(e, "ntrip:A"), as_source(e, "ntrip:B", af0=e.fields["af0"] + 2),
                  as_source(e, "rinex:f", af0=e.fields["af0"] + rinex_af0)]
    outcomes = set()
    for order in itertools.permutations(deliveries):
        s = Store()
        for d in order:
            s.add_ephemeris(copy.deepcopy(d), e.ref)
        outcomes.add(_outcome(s, e.key))
        outcomes.add(_outcome(Store.from_json(json.loads(json.dumps(s.to_json()))), e.key))
    assert len(outcomes) == 1
    status, fields, *_ , ambiguous = outcomes.pop()
    assert status == want
    assert ambiguous == (("rinex:f",) if want == DISPUTED else ())
    if want == OK:
        assert dict(fields)["af0"] == e.fields["af0"]


def test_window_is_always_the_served_versions():
    """Item 2. Was: a version disputed and then confirmed kept the other version's window,
    here an hour past its own fit interval."""
    e = _gps_record()
    long = as_source(e, "ntrip:B", fit_interval=1 - e.fields["fit_interval"])
    assert long.window() != e.window()
    for order in itertools.permutations([long, as_source(e, "ntrip:A"), as_source(e, "ntrip:C")]):
        s = Store()
        for d in order:
            s.add_ephemeris(copy.deepcopy(d), e.ref)
            entry = s.entries[e.key]
            assert (entry.valid_from, entry.valid_until) == entry.eph.window()
        assert entry.status == OK and entry.eph.fields["fit_interval"] == e.fields["fit_interval"]


def test_rinex_header_without_leap_seconds_takes_the_supplied_offset():
    """Item 6. Was: a header with no LEAP SECONDS line gave dtLS 18 whatever the store's."""
    from .test_store import FIXTURES
    text = "\n".join(line for line in (FIXTURES / "hour3540.26n").read_text().splitlines()
                     if line[60:80].strip() != "LEAP SECONDS")
    for leap in (18, 19):
        utc = [p for p in rinex_nav.parse(text, "rinex:x", 0, leap).params if p.kind == "utc"]
        assert utc and all(p.fields["dt_ls"] == leap for p in utc)


def test_borrowed_leap_announcement_lasts_no_longer_than_itself():
    """Item 3. Was: an announcement with 10 s left was served with a set valid 4,000 s more."""
    s, now = store_now()
    utc = Param("gps", "utc", {"a0": 0, "a1": 0, "tot": 0, "wnt": 0, "dt_ls": 18,
                               "dt_lsf": None, "wn_lsf": None, "dn": None},
                now - 3600, now + 4000, now, "rinex:v2", now - 3600)
    s.params[("gps", "utc")] = utc
    margin = assist.MARGIN
    s.leap_detail = {"dt_lsf": 18, "wn_lsf": 100, "dn": 7, "ref": now - 7200, "valid_until": now + 10}
    assert s.param("gps", "utc", now, margin).fields["dt_lsf"] is None          # too little left
    s.leap_detail["valid_until"] = now + 2000
    p = s.param("gps", "utc", now, margin)
    assert p.fields["dt_lsf"] == 18 and p.valid_until == now + 2000               # the shorter window


def test_version_2_snapshot_still_read():
    """The snapshot now keeps every delivery (version 3); a version 2 one is read and
    gives the same records."""
    s, now = store_now()
    e = _gps_record()
    s.add_ephemeris(as_source(e, "ntrip:A"), e.ref)
    v3 = s.to_json()
    v2 = dict(v3, version=2, entries=[])
    for en in s.entries.values():                  # as version 2 wrote it
        v2["entries"].append({
            "system": en.eph.system, "sv": en.eph.sv, "ref": en.eph.ref, "iod": en.eph.iod,
            "received": en.eph.received,
            "variants": [{"fields": v.fields, "sources": v.sources, "basis": v.basis,
                          "worst_acc": v.worst_acc, "members": v.members} for v in en.variants],
            "chosen": next(i for i, v in enumerate(en.variants) if v.fields is en.eph.fields),
            "status": en.status, "note": en.note, "jump": en.jump,
            "valid_from": en.valid_from, "valid_until": en.valid_until})
    a = Store.from_json(json.loads(json.dumps(v3)))
    b = Store.from_json(json.loads(json.dumps(v2)))
    assert {k: _outcome(a, k)[:3] for k in a.entries} == {k: _outcome(b, k)[:3] for k in b.entries}
