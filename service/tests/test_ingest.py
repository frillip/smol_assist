"""The ingest service: RINEX scanning, NTRIP frames into the store, snapshots."""

from __future__ import annotations

import gzip
import json
import os

import pytest

from smol_assist import ingest as ing
from smol_assist import rinex_nav, rtcm
from smol_assist.config import NtripConfig
from smol_assist.store import STORE_FILE

from .helpers import FIXTURES

PART = FIXTURES / "BRDC00IGS_R_20263530000_01D_MN_part.rnx"
NTRIP = NtripConfig("caster.test", 443, "user", "secret", ("BCEP00BKG0",))


def records():
    nf = rinex_nav.parse(PART.read_text(), "x", 0)
    refs = sorted(e.ref for e in nf.ephemerides)
    return nf, refs[len(refs) // 2]


def put_raw(tmp_path, rel, text, mtime):
    path = tmp_path / "raw" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(text.encode()))
    os.utime(path, (mtime, mtime))
    return path


def test_scan_reads_new_and_rewritten_files_once(tmp_path):
    nf, now = records()
    path = put_raw(tmp_path, "daily/2026/brdc/part.rnx.gz", PART.read_text(), now)
    i = ing.Ingest(tmp_path, None)
    i.scan(now)
    first = len(i.store.entries)
    assert first > 0 and i.status["rinex"]["files"] == 1
    i.scan(now + 60)                                       # unchanged: not read again
    assert i.status["rinex"]["files"] == 1
    os.utime(path, (now + 120, now + 120))                 # rewritten in place: read again
    i.scan(now + 180)
    assert i.status["rinex"]["files"] == 2 and len(i.store.entries) == first


def test_snapshot_survives_restart(tmp_path):
    nf, now = records()
    put_raw(tmp_path, "daily/2026/brdc/part.rnx.gz", PART.read_text(), now)
    i = ing.Ingest(tmp_path, None)
    i.scan(now)
    i.write(now)
    snapshot = json.loads((tmp_path / STORE_FILE).read_text())
    assert snapshot["generated"] == now and snapshot["ingested"]
    again = ing.Ingest(tmp_path, None)
    assert again.store.entries.keys() == i.store.entries.keys()
    assert again.ingested == i.ingested


class FakeResponse:
    def __init__(self, status=200, kind="gnss/data", chunks=()):
        self.status_code, self.headers, self.chunks = status, {"Content-Type": kind}, chunks

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, chunk_size=None):
        yield from self.chunks


class FakeSession:
    def __init__(self, response):
        self.response, self.calls = response, []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def test_stream_feeds_the_store_and_confirms_rinex(tmp_path):
    nf, now = records()
    put_raw(tmp_path, "daily/2026/brdc/part.rnx.gz", PART.read_text(), now)
    i = ing.Ingest(tmp_path, NTRIP)
    i.scan(now)
    e = next(x for x in nf.ephemerides if x.system == "gal")
    frame = rtcm.encode(1046, {**e.fields, "sv": e.sv})
    msm = (1077 << 4).to_bytes(2, "big") + bytes(8)        # an observation message: counted, not used
    head = bytes([0xD3, 0, len(msm)]) + msm
    stream = [b"\x00\x01", frame[:30], frame[30:], head + rtcm.crc24q(head).to_bytes(3, "big")]
    session = FakeSession(FakeResponse(chunks=stream))
    real_time = ing.time.time
    ing.time.time = lambda: e.ref + 60
    try:
        i._stream(session, "https://caster.test:443/BCEP00BKG0", "BCEP00BKG0", NTRIP)
    finally:
        ing.time.time = real_time
    st = i.status["ntrip"]["BCEP00BKG0"]
    assert st["connected"] and st["messages"] == {"1046": 1, "1077": 1} and st["records"] == {"confirmed": 1}
    assert i.store.agreement == {"ntrip:BCEP00BKG0|rinex": {"exact": 1, "within_1lsb": 0, "disputed": 0}}
    url, kwargs = session.calls[0]
    assert url.startswith("https://") and kwargs["auth"] == ("user", "secret")


@pytest.mark.parametrize("response,error", [
    (FakeResponse(401), ing._AuthFailed),
    (FakeResponse(200, "gnss/sourcetable"), ValueError),
    (FakeResponse(503), ValueError),
])
def test_stream_refusals(tmp_path, response, error):
    i = ing.Ingest(tmp_path, NTRIP)
    with pytest.raises(error):
        i._stream(FakeSession(response), "https://caster.test/BCEP00BKG0", "BCEP00BKG0", NTRIP)
