"""The contract test: responses rendered by this service, read by the library as a client reads them.

The library (the portable C reader, store and plan in ../src) is what a Smol Clock reads
/assist with, and clients in the field cannot be updated with the service. So every change to the service is checked here against the C code: the app
renders real responses (frames and fields, with and without a position, each receiver
family's systems, errors) from a store holding every system, and the C reader, built on
this host with the sanitisers, must take each one whole:

- the header (version, generated, expires, refresh_after, location) as sent;
- every record with a frame kept, byte for byte, with its window, unless the family
  cannot take it (BeiDou above 37 on an M9 or F10, GLONASS on an F10), and nothing else;
- nothing refused as bad, no duplicates, no room or memory short;
- the plan with nothing held: the usable records in the API's injection order;
- the limits in API.md (Compatibility): keys, nesting and strings within what the reader
  holds.

The service never serves a record within its margin of expiry, so the plan's own margin
(and the reader's other edges) are checked by the library's unit tests, run here too.

Cut into different pieces each run (the seed), as a network read would. Needs gcc;
skipped without it. SMOL_ASSIST_C_DIR points it at another copy of the same files (an
earlier release's, say, to check that clients in the field still read this service)
instead of ../src.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import random
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from smol_assist.app import create_app
from smol_assist.store import write_snapshot

from .test_ubx_mga import NF, NOW, store as encoder_store

API = "/smol/assist/api/v1"
ROOT = Path(__file__).resolve().parents[2]
LIBRARY = Path(os.environ.get("SMOL_ASSIST_C_DIR", ROOT / "src")).resolve()
TESTS = ROOT / "tests"
READER = TESTS / "contract_reader.c"

SYSTEMS = ["gps", "gal", "bds", "qzss", "glo"]                     # AssistSystem order
KINDS = ["utc", "time_offset", "iono", "ephemeris"]                 # AssistKind order
FAMILIES = {"unknown": (0, 37, True), "m9": (1, 37, True), "f10": (2, 37, False), "f9": (3, 63, True)}
MARGIN_S = 600
OK, ERROR, STALE = "OK", "the server's error", "generated more than 10 min from our UTC"  # assist_parse_result_name
# The reader's limits (assist_json.h): key bytes - 1, depth, text bytes - 1.
KEY_MAX, DEPTH_MAX, TEXT_MAX = 23, 8, 159


@pytest.fixture(scope="module")
def reader(tmp_path_factory):
    cc = shutil.which("gcc") or shutil.which("cc")
    if cc is None:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("library") / "contract_reader"
    sources = [str(LIBRARY / n) for n in ("assist_json.c", "assist_store.c", "assist_plan.c")]
    flags = ["-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror"]
    san = ["-fsanitize=address,undefined", "-fno-omit-frame-pointer"]
    built = subprocess.run([cc, *flags, *san, "-I", str(LIBRARY), "-o", str(out), str(READER), *sources],
                           capture_output=True, text=True)
    if built.returncode != 0 and "sanitize" in built.stderr:
        built = subprocess.run([cc, *flags, "-I", str(LIBRARY), "-o", str(out), str(READER), *sources],
                               capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    return out


def full_store():
    """Every system, parameters included, and a BeiDou satellite above 37."""
    s = encoder_store()
    high = copy.deepcopy(next(e for e in NF.ephemerides if e.system == "bds"))
    high.sv = 45
    s.add_ephemeris(high, NOW)
    return s


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    data = tmp_path_factory.mktemp("store")
    status = {"ntrip": {"A": {"connected": True}}, "rinex": {}, "ingest": {"software": "t"}}
    write_snapshot(data, full_store().to_json({"generated": NOW, "status": status}))
    return create_app(str(data)).test_client()


_address = iter(range(1, 1 << 20))


def fetch(app, query, monkeypatch, now=NOW + 30):
    monkeypatch.setattr(time, "time", lambda: now)
    n = next(_address)
    return app.get(f"{API}/assist?{query}", environ_base={"REMOTE_ADDR": f"10.{n >> 16}.{n >> 8 & 255}.{n & 255}"})


def read(reader, tmp_path, body: bytes, family: int, utc: int, seed: int) -> dict:
    path = tmp_path / f"response-{seed}.json"
    path.write_bytes(body)
    run = subprocess.run([str(reader), str(path), str(family), str(utc), str(seed)],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0 and not run.stderr, run.stderr
    return json.loads(run.stdout)


def expected(doc: dict, beidou_max: int, glonass: bool, utc: int):
    """(records the reader must keep, as its tuples; how many the family drops)."""
    kept, dropped = [], 0
    for s_index, system in enumerate(SYSTEMS):
        block = doc.get("gnss", {}).get(system, {})
        for k_index, kind in enumerate(KINDS):
            entries = block.get(kind)
            if entries is None:
                continue
            for r in entries if kind == "ephemeris" else [entries]:
                if not r.get("ubx"):
                    continue
                sv = r.get("sv", 0) if kind == "ephemeris" else 0
                if (system == "bds" and kind == "ephemeris" and sv > beidou_max) or (system == "glo" and not glonass):
                    dropped += 1
                    continue
                kept.append((s_index, k_index, sv, r["valid_from"], r["valid_until"],
                             base64.b64decode(r["ubx"]).hex()))
    return kept, dropped


def limits(value, depth=1):
    """The deepest nesting, longest key and longest string in a decoded document."""
    if isinstance(value, dict):
        sub = [limits(v, depth + 1) for v in value.values()] or [(depth, 0, 0)]
        return (max(d for d, _, _ in sub), max([len(k) for k in value] + [k for _, k, _ in sub]),
                max(t for _, _, t in sub))
    if isinstance(value, list):
        sub = [limits(v, depth + 1) for v in value] or [(depth, 0, 0)]
        return max(d for d, _, _ in sub), max(k for _, k, _ in sub), max(t for _, _, t in sub)
    return depth - 1, 0, len(value) if isinstance(value, str) else len(json.dumps(value))


QUERIES = [
    "content=ubx",                                                  # a clock with no position
    "content=ubx&gnss=gps,gal,bds,qzss,glo&lat=51.2&lon=-1.8&prec=1",  # a clock, M9, with one
    "content=ubx&gnss=gps,gal,bds,qzss&lat=51.2&lon=-1.8&prec=1",   # an F10
    "content=fields,ubx",                                           # frames among fields
    "content=fields",                                               # no frames at all
    "content=ubx&lat=-33.9&lon=151.2&prec=1",                       # elsewhere
]


def test_store_holds_every_system(app, monkeypatch):
    doc = fetch(app, "content=ubx", monkeypatch).get_json()
    framed = set()
    for system, block in doc["gnss"].items():
        for kind, value in block.items():
            records = value if isinstance(value, list) else [value]
            if any(isinstance(r, dict) and r.get("ubx") for r in records):
                framed.add((system, kind))
    assert {s for s, _ in framed} == set(SYSTEMS) and {"ephemeris", "utc", "iono", "time_offset"} <= {k for _, k in framed}
    assert any(r["sv"] > 37 for r in doc["gnss"]["bds"]["ephemeris"])


@pytest.mark.parametrize("query", QUERIES)
@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_library_reads_what_the_service_sends(reader, app, monkeypatch, tmp_path, query, family):
    response = fetch(app, query, monkeypatch)
    assert response.status_code == 200
    body = response.get_data()
    doc = json.loads(body)
    code, beidou_max, glonass = FAMILIES[family]
    utc = NOW + 60
    want, dropped = expected(doc, beidou_max, glonass, utc)
    for seed in random.Random(f"{query}{family}").sample(range(1, 1 << 30), 3):
        got = read(reader, tmp_path, body, code, utc, seed)
        assert got["result"] == OK
        assert (got["version"], got["generated"], got["expires"], got["refresh_after"]) == \
            (doc["version"], doc["generated"], doc["expires"], doc["refresh_after"])
        loc = doc.get("location")
        if loc:
            assert got["location"] == [round(loc["lat"] * 1e7), round(loc["lon"] * 1e7), loc["radius_m"]]
        else:
            assert got["location"] is None
        assert sorted(map(tuple, got["items"])) == sorted(want)
        assert got["not_kept"] == {"bad": 0, "not_taken": dropped, "full": 0, "duplicates": 0, "no_memory": 0}
        items = [tuple(i) for i in got["items"]]
        planned = [items[i] for i in got["plan"]]
        usable = [w for w in want if w[3] <= utc and utc + MARGIN_S <= w[4]]
        order = sorted(usable, key=lambda w: (w[0], w[1], w[2]))
        has_ephemeris = any(w[1] == KINDS.index("ephemeris") for w in usable)
        assert planned == (order if has_ephemeris else [])


@pytest.mark.parametrize("query", QUERIES)
def test_responses_within_the_readers_limits(app, monkeypatch, query):
    depth, key, text = limits(fetch(app, query, monkeypatch).get_json())
    assert depth <= DEPTH_MAX and key <= KEY_MAX and text <= TEXT_MAX, (depth, key, text)


@pytest.mark.parametrize("query,status,code", [
    ("content=ubx&gnss=gps,sbas,xyz", 400, "invalid_gnss"),
    ("content=ubx&lat=51.2", 400, "incomplete_coordinates"),
])
def test_library_reads_errors(reader, app, monkeypatch, tmp_path, query, status, code):
    response = fetch(app, query, monkeypatch)
    assert response.status_code == status
    got = read(reader, tmp_path, response.get_data(), 1, NOW + 60, 7)
    assert got["result"] == ERROR and got["error_code"] == code and got["items"] == []


def test_library_refuses_a_stale_response(reader, app, monkeypatch, tmp_path):
    body = fetch(app, "content=ubx", monkeypatch).get_data()
    got = read(reader, tmp_path, body, 1, NOW + 30 + 601, 11)
    assert got["result"] == STALE


def test_library_reads_the_rate_limit(reader, app, monkeypatch, tmp_path):
    monkeypatch.setattr(time, "time", lambda: NOW + 30)
    codes = []
    for _ in range(6):
        response = app.get(f"{API}/assist?content=ubx", environ_base={"REMOTE_ADDR": "192.0.2.9"})
        codes.append(response.status_code)
    assert codes[-1] == 429
    got = read(reader, tmp_path, response.get_data(), 1, NOW + 60, 13)
    assert got["result"] == ERROR and got["error_code"] == "rate_limited" and got["items"] == []


def test_library_unit_tests(tmp_path):
    cc = shutil.which("gcc") or shutil.which("cc")
    if cc is None:
        pytest.skip("no C compiler")
    if LIBRARY != ROOT / "src":
        pytest.skip("another copy: these unit tests are this one's")
    out = tmp_path / "test_core"
    sources = [str(LIBRARY / n) for n in ("assist_json.c", "assist_store.c", "assist_plan.c")]
    built = subprocess.run([cc, "-std=c99", "-O1", "-g", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                            "-fsanitize=address,undefined", "-I", str(LIBRARY), "-o", str(out),
                            str(TESTS / "test_core.c"), *sources],
                           capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    run = subprocess.run([str(out)], cwd=TESTS, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0 and " 0 failures" in run.stdout, run.stdout + run.stderr
