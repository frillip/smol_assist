"""The fetcher's schedule and bookkeeping, against a fake archive."""

from __future__ import annotations

import os

from smol_assist import datasets as ds
from smol_assist.acquire import Acquirer
from smol_assist.state import empty_state, read_state, write_state

from .helpers import DAY354, GPS_FIXTURE, STATION_FIXTURE, FakeClient, gz, make_config

H21 = DAY354 + 21 * 3600
STATION_REL = "hourly/2026/354/21/APO100USA_R_20263542100_01H_MN.rnx.gz"
OTHER_REL = "hourly/2026/354/21/WTZR00DEU_R_20263542100_01H_MN.rnx.gz"
MERGED_REL = "hourly/2026/354/hour3540.26n.gz"
DAILY_353 = "daily/2026/brdc/BRDC00IGS_R_20263530000_01D_MN.rnx.gz"
DAILY_352 = "daily/2026/brdc/BRDC00IGS_R_20263520000_01D_MN.rnx.gz"


def run(tmp_path, client, now, state=None, **config):
    state = state if state is not None else empty_state()
    ok = Acquirer(make_config(tmp_path, **config), client, state, now=now).run()
    return ok, state


def test_station_fetched_once_then_left_alone(tmp_path):
    client = FakeClient({STATION_REL: gz(STATION_FIXTURE), OTHER_REL: gz(STATION_FIXTURE)})
    now = H21 + 3600 + 6 * 60          # 22:06, first poll for hour 21 due
    ok, state = run(tmp_path, client, now)
    assert ok
    entry = state["datasets"][ds.STATION_HOURLY]["stations"]["APO100USA"]["file"]
    assert entry["covers"] == {"start": H21, "end": H21 + 3600}
    assert entry["expires"] == H21 + 3600 + ds.STATION_STALE_AFTER
    assert entry["summary"]["systems"]["G"]["records"] == 3
    assert (tmp_path / "raw" / STATION_REL).is_file()
    assert ("get", OTHER_REL) not in client.requests         # not configured

    client.requests.clear()
    run(tmp_path, client, now + 120, state)                   # nothing due
    run(tmp_path, client, H21 + 3600 + 16 * 60, state)        # due, but already held
    assert not any(kind == "get" and rel.startswith("hourly/2026/354/21/") for kind, rel in client.requests)
    assert not any(kind == "list" for kind, _ in client.requests)


def test_station_missing_counted_at_last_poll(tmp_path):
    client = FakeClient({})
    state = empty_state()
    run(tmp_path, client, H21 + 3600 + 6 * 60, state)
    station = state["datasets"][ds.STATION_HOURLY]["stations"]["APO100USA"]
    # The first run (22:06) catches up on hour 19 (its last poll) and hour 20 (not yet).
    assert station["missed"] == 1 and station["last_missed_hour"] == H21 - 2 * 3600
    for minute in (16, 31, 46, 61, 76, 91):
        run(tmp_path, client, H21 + 3600 + minute * 60, state)
    assert station["missed"] == 2 and station["last_missed_hour"] == H21 - 3600
    run(tmp_path, client, H21 + 3600 + 121 * 60, state)         # 00:01, last poll for hour 21
    assert station["missed"] == 3 and station["last_missed_hour"] == H21
    lists = [rel for kind, rel in client.requests if kind == "list" and rel.endswith("/21")]
    assert len(lists) == len(ds.STATION_POLL_OFFSETS)           # one per scheduled poll


def test_late_station_still_fetched(tmp_path):
    """A station that publishes at +61 min (LICC00GBR does, every hour) is picked up."""
    client = FakeClient({})
    state = empty_state()
    for minute in (6, 16, 31, 46, 60):
        run(tmp_path, client, H21 + 3600 + minute * 60, state)
    client.files[STATION_REL] = gz(STATION_FIXTURE)            # appears at 23:01
    run(tmp_path, client, H21 + 3600 + 76 * 60, state)
    entry = state["datasets"][ds.STATION_HOURLY]["stations"]["APO100USA"]
    assert entry["file"]["covers"]["start"] == H21
    assert entry.get("last_missed_hour") != H21


def test_bad_file_never_installed(tmp_path):
    import gzip
    client = FakeClient({STATION_REL: gzip.compress(b"not rinex\n")})
    ok, state = run(tmp_path, client, H21 + 3600 + 6 * 60)
    station_ds = state["datasets"][ds.STATION_HOURLY]
    assert ok                                                   # a bad file is not an auth failure
    assert "file" not in station_ds["stations"].get("APO100USA", {})
    assert "RINEX VERSION" in station_ds["last_error"]
    assert not (tmp_path / "raw" / STATION_REL).exists()
    assert not [p for p in (tmp_path / "raw").rglob(".part-*")]


def test_merged_change_detection(tmp_path):
    body = gz(GPS_FIXTURE)
    client = FakeClient({MERGED_REL: body})
    t1 = DAY354 + 22 * 3600 + 16 * 60
    _, state = run(tmp_path, client, t1)
    record = state["datasets"][ds.GPS_HOURLY_MERGED]["file"]
    assert record["changed"] == t1 and record["expires"] == t1 + ds.MERGED_STALE_AFTER

    t2 = t1 + 30 * 60                                           # 22:46, same content
    run(tmp_path, client, t2, state)
    record = state["datasets"][ds.GPS_HOURLY_MERGED]["file"]
    assert record["changed"] == t1 and record["checked"] == t2

    text = GPS_FIXTURE.read_text().replace(" 1 26 12 20  0  0  0.0", " 1 26 12 20  2  0  0.0", 1)
    import gzip
    client.files[MERGED_REL] = gzip.compress(text.encode(), mtime=0)
    t3 = t2 + 30 * 60                                           # 23:16, rewritten upstream
    run(tmp_path, client, t3, state)
    record = state["datasets"][ds.GPS_HOURLY_MERGED]["file"]
    assert record["changed"] == t3 and record["expires"] == t3 + ds.MERGED_STALE_AFTER


def test_merged_falls_back_to_yesterday_early_in_the_day(tmp_path):
    yesterday_rel = "hourly/2026/353/hour3530.26n.gz"
    client = FakeClient({yesterday_rel: gz(GPS_FIXTURE)})
    _, state = run(tmp_path, client, DAY354 + 16 * 60)          # 00:16, today's not there yet
    assert state["datasets"][ds.GPS_HOURLY_MERGED]["file"]["covers"]["start"] == DAY354 - 86400
    assert state["datasets"][ds.GPS_HOURLY_MERGED].get("last_error") is None


def test_daily_schedule(tmp_path):
    client = FakeClient({DAILY_353: gz(STATION_FIXTURE), DAILY_352: gz(STATION_FIXTURE)})
    _, state = run(tmp_path, client, DAY354 + 9 * 3600)         # 09:00: only day 352 is due
    assert state["datasets"][ds.MULTI_GNSS_DAILY]["file"]["covers"]["start"] == DAY354 - 2 * 86400
    assert ("get", DAILY_353) not in client.requests

    run(tmp_path, client, DAY354 + 13 * 3600 + 60, state)       # 13:01: day 353 now
    record = state["datasets"][ds.MULTI_GNSS_DAILY]["file"]
    assert record["covers"]["start"] == DAY354 - 86400
    assert record["expires"] == DAY354 - 86400 + ds.DAILY_STALE_AFTER


def test_daily_retry_is_hourly(tmp_path):
    client = FakeClient({DAILY_352: gz(STATION_FIXTURE)})
    state = empty_state()
    for minute in range(0, 60, 5):
        run(tmp_path, client, DAY354 + 13 * 3600 + minute * 60, state)
    assert client.requests.count(("get", DAILY_353)) == 1


def test_auth_failure_stops_the_run(tmp_path):
    client = FakeClient({STATION_REL: gz(STATION_FIXTURE)})
    client.auth_fail = True
    ok, state = run(tmp_path, client, H21 + 3600 + 6 * 60)
    assert not ok
    assert state["fetcher"]["auth_error"] == "refused" and state["fetcher"]["last_run_ok"] is False
    assert len(client.requests) == 1                            # nothing after the refusal


def test_prune_keeps_current_files(tmp_path):
    client = FakeClient({STATION_REL: gz(STATION_FIXTURE)})
    now = H21 + 3600 + 6 * 60
    _, state = run(tmp_path, client, now)
    old = tmp_path / "raw" / "hourly/2026/340/05/OLD000XXX_R_20263400500_01H_MN.rnx.gz"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"x")
    os.utime(old, (now - 10 * 86400, now - 10 * 86400))
    current = tmp_path / "raw" / STATION_REL
    os.utime(current, (now - 10 * 86400, now - 10 * 86400))   # old on disk, but still the newest
    run(tmp_path, client, now + 60, state)
    assert not old.exists() and not old.parent.exists()
    assert current.exists()


def test_state_round_trip(tmp_path):
    client = FakeClient({STATION_REL: gz(STATION_FIXTURE)})
    _, state = run(tmp_path, client, H21 + 3600 + 6 * 60)
    write_state(tmp_path, state)
    assert read_state(tmp_path) == state
    assert oct(os.stat(tmp_path / "state.json").st_mode & 0o777) == "0o640"
