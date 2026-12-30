"""The web endpoints, against the files the fetcher and the ingest service write."""

from __future__ import annotations

import time

import pytest

from smol_assist import datasets as ds
from smol_assist import rinex_nav
from smol_assist.acquire import Acquirer
from smol_assist.app import RateLimiter, create_app
from smol_assist.state import empty_state, write_state
from smol_assist.store import Store, write_snapshot

from .helpers import FIXTURES, FakeClient, GPS_FIXTURE, STATION_FIXTURE, gz, make_config

API = "/smol/assist/api/v1"
PART = FIXTURES / "BRDC00IGS_R_20263530000_01D_MN_part.rnx"


def fresh_state(tmp_path, now):
    """A state as the fetcher leaves it just after fetching hour H-1."""
    hour = now - now % 3600 - 3600
    tm = time.gmtime(hour)
    station_rel = (f"hourly/{tm.tm_year}/{tm.tm_yday:03d}/{tm.tm_hour:02d}/"
                   f"APO100USA_R_{tm.tm_year}{tm.tm_yday:03d}{tm.tm_hour:02d}00_01H_MN.rnx.gz")
    day = now - now % 86400
    client = FakeClient({station_rel: gz(STATION_FIXTURE), ds.merged_path(day): gz(GPS_FIXTURE)})
    state = empty_state()
    Acquirer(make_config(tmp_path), client, state, now=hour + 3600 + 16 * 60).run()
    return state


def write_store(tmp_path, generated=None):
    """A store as the ingest service writes it, from the day-353 fixture; returns a good 'now'."""
    nf = rinex_nav.parse(PART.read_text(), "rinex:part", 0)
    refs = sorted(e.ref for e in nf.ephemerides)
    now = refs[len(refs) // 2]
    store = Store()
    store.add_many(nf.params + nf.ephemerides, now)
    status = {"ntrip": {"BCEP00BKG0": {"connected": True}}, "rinex": {}, "ingest": {"software": "t"}}
    write_snapshot(tmp_path, store.to_json({"generated": generated or now, "status": status}))
    return now


@pytest.fixture
def client(tmp_path):
    return create_app(str(tmp_path)).test_client()


def freeze(monkeypatch, now):
    monkeypatch.setattr(time, "time", lambda: now)


def test_health(client):
    assert client.get(f"{API}/health").get_json() == {"status": "ok"}


def test_not_ready_without_files(client):
    response = client.get(f"{API}/ready")
    assert response.status_code == 503
    assert response.get_json()["status"] == "not_ready"
    assert client.get(f"{API}/dataset").status_code == 503
    assert client.get(f"{API}/assist?content=fields").status_code == 503


def test_ready_with_store(tmp_path, client, monkeypatch):
    now = write_store(tmp_path)
    freeze(monkeypatch, now + 30)
    body = client.get(f"{API}/ready").get_json()
    assert body["status"] == "ready" and body["store"] and body["ephemerides"] and body["ntrip"]
    assert body["utc_parameters"] and not body["fetcher"]      # no fetcher state: reported, not gating


def test_stale_store_is_not_ready(tmp_path, client, monkeypatch):
    now = write_store(tmp_path)
    freeze(monkeypatch, now + 600)
    body = client.get(f"{API}/ready").get_json()
    assert body["status"] == "not_ready" and not body["store"]


def test_dataset_reports_files_and_store(tmp_path, client, monkeypatch):
    real_now = int(time.time())
    write_state(tmp_path, fresh_state(tmp_path, real_now))
    store_now = write_store(tmp_path)
    data = client.get(f"{API}/dataset").get_json()
    assert data["datasets"][ds.STATION_HOURLY]["files"][0]["station"] == "APO100USA"
    assert "path" not in data["datasets"][ds.STATION_HOURLY]["files"][0]
    assert data["store"]["gnss"]["gps"]["records"] > 0 and data["store"]["generated"] == store_now
    assert data["store"]["ntrip"] == {"BCEP00BKG0": {"connected": True}}
    assert list(data) == sorted(data)


def test_assist_fields(tmp_path, client, monkeypatch):
    now = write_store(tmp_path)
    freeze(monkeypatch, now)
    response = client.get(f"{API}/assist?gnss=gps,gal&lat=51.18&lon=-1.83&content=fields")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert set(body["gnss"]) == {"gps", "gal"}
    assert body["gnss"]["gps"]["ephemeris"] and body["location"]["lat"] == 51.18
    assert list(body) == sorted(body)


def test_assist_errors_use_tzinfo_shape(tmp_path, client, monkeypatch):
    write_store(tmp_path)
    response = client.get(f"{API}/assist?format=ubx&content=fields")
    assert response.status_code == 400
    assert response.get_json() == {"error": {"code": "invalid_content",
                                             "message": "format=ubx returns UBX frames only: content=ubx or none"}}


def test_assist_rate_limit(tmp_path, monkeypatch):
    now = write_store(tmp_path)
    freeze(monkeypatch, now)
    c = create_app(str(tmp_path)).test_client()
    codes = [c.get(f"{API}/assist?content=fields&gnss=gps").status_code for _ in range(5)]
    assert codes == [200, 200, 200, 200, 429]
    limited = c.get(f"{API}/assist?content=fields")
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    freeze(monkeypatch, now + 300)                 # the host's clock moved on: not enough
    assert c.get(f"{API}/assist?content=fields&gnss=gps").status_code == 429
    later = time.monotonic() + 300                 # 12 an hour: one more after 5 min
    monkeypatch.setattr(time, "monotonic", lambda: later)
    assert c.get(f"{API}/assist?content=fields&gnss=gps").status_code == 200


def test_rate_limit_keys():
    assert RateLimiter.key("2001:db8:1:2:3:4:5:6") == "2001:db8:1:2::/64"
    assert RateLimiter.key("::ffff:192.0.2.7") == "192.0.2.7"
    assert RateLimiter.key("192.0.2.7") == "192.0.2.7"


def test_trusted_proxy_address(tmp_path, monkeypatch):
    now = write_store(tmp_path)
    freeze(monkeypatch, now)
    monkeypatch.setenv("SMOL_ASSIST_TRUST_PROXY", "1")
    c = create_app(str(tmp_path)).test_client()
    for i in range(4):
        assert c.get(f"{API}/assist?content=fields", headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 200
    assert c.get(f"{API}/assist?content=fields", headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 429
    # Another address has its own bucket; a forged earlier entry is ignored.
    assert c.get(f"{API}/assist?content=fields",
                 headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"}).status_code == 200


def test_unknown_endpoint(client):
    response = client.get(f"{API}/nope")
    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "not_found"
