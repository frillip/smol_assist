"""The capture tool keeps only whole ephemeris frames, and nothing on a refusal."""

from __future__ import annotations

import pytest

from smol_assist import capture, rtcm

from .test_ingest import NTRIP, FakeResponse, FakeSession


class Session(FakeSession):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_keeps_only_ephemeris_frames(tmp_path, monkeypatch):
    eph = rtcm.encode(1042, {"sv": 7, "toe": 100})
    other = rtcm.frame((1077 << 4).to_bytes(2, "big") + bytes(8))
    session = Session(FakeResponse(chunks=[b"\x00", eph[:20], eph[20:] + other]))
    monkeypatch.setattr(capture, "ntrip_session", lambda: session)
    out = tmp_path / "cap" / "x.rtcm3"
    assert capture.capture(NTRIP, "BCEP00BKG0", 60, out) == 0
    assert out.read_bytes() == eph
    assert session.calls[0][0] == "https://caster.test:443/BCEP00BKG0"


def test_refusal_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "ntrip_session", lambda: Session(FakeResponse(401)))
    out = tmp_path / "x.rtcm3"
    with pytest.raises(capture._AuthFailed):
        capture.capture(NTRIP, "BCEP00BKG0", 60, out)
    assert not list(tmp_path.iterdir())
