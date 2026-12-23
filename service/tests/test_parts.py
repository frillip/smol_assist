"""RINEX checks, dataset paths and schedules, configuration, archive client."""

from __future__ import annotations

import base64
import gzip
import json
import os

import pytest
import requests

from smol_assist import cddis, datasets, rinex
from smol_assist.config import ConfigError, load_config

from .helpers import DAY354, GPS_FIXTURE, STATION_FIXTURE


# --- RINEX --------------------------------------------------------------------------

def test_rinex2_gps_summary():
    summary = rinex.summarise(GPS_FIXTURE.read_text())
    assert summary.version == "2"
    assert summary.systems["G"].records == 6
    assert summary.systems["G"].newest == DAY354


def test_rinex3_mixed_summary():
    summary = rinex.summarise(STATION_FIXTURE.read_text())
    assert summary.version == "3.04"
    assert {s: c.records for s, c in summary.systems.items()} == {"G": 3, "R": 3, "E": 3, "C": 3}
    newest_g = summary.systems["G"].newest
    assert DAY354 <= newest_g < DAY354 + 86400


@pytest.mark.parametrize("text, message", [
    ("hello\n", "RINEX VERSION / TYPE"),
    ("     3.04           O: OBS              M: MIXED            RINEX VERSION / TYPE\n", "not a GPS"),
    ("     3.04           N: GNSS NAV DATA    M: MIXED            RINEX VERSION / TYPE\n", "END OF HEADER"),
    ("     3.04           N: GNSS NAV DATA    M: MIXED            RINEX VERSION / TYPE\n"
     + " " * 60 + "END OF HEADER\n", "no navigation records"),
])
def test_rinex_rejects(text, message):
    with pytest.raises(rinex.RinexError, match=message):
        rinex.summarise(text)


def test_gzip_bomb_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(rinex, "MAX_TEXT_BYTES", 1000)
    path = tmp_path / "x.gz"
    path.write_bytes(gzip.compress(b"0" * 5000))
    with pytest.raises(rinex.RinexError, match="expands"):
        rinex.read_gzip_text(path)


# --- dataset paths and schedules ------------------------------------------------------

def test_paths():
    assert datasets.merged_path(DAY354) == "hourly/2026/354/hour3540.26n.gz"
    assert datasets.daily_path(DAY354 - 86400) == "daily/2026/brdc/BRDC00IGS_R_20263530000_01D_MN.rnx.gz"
    assert datasets.station_dir(DAY354 + 21 * 3600) == "hourly/2026/354/21"


def test_station_file_names():
    hour = DAY354 + 21 * 3600
    assert datasets.station_file_hour("APO100USA_R_20263542100_01H_MN.rnx.gz") == ("APO100USA", hour)
    assert datasets.station_file_hour("APO100USA_S_20263542100_01H_MN.rnx.gz") == ("APO100USA", hour)
    for bad in ("../../etc/passwd", "APO100USA_R_20263542100_01H_MN.rnx.gz/..",
                "APO100USA_R_20263542100_01H_GN.rnx.gz", "APO100USA_R_20263672100_01H_MN.rnx.gz",
                "APO100USA_R_20263542400_01H_MN.rnx.gz"):
        assert datasets.station_file_hour(bad) is None


def test_is_due():
    offsets = (300, 900)
    assert not datasets.is_due(1000, [1000], offsets, None)          # first offset not reached
    assert datasets.is_due(1300, [1000], offsets, None)
    assert not datasets.is_due(1400, [1000], offsets, 1350)          # polled since 1300
    assert datasets.is_due(1900, [1000], offsets, 1350)              # 1900 passed since
    assert datasets.latest_due(5000, [1000, 4600], offsets) == 4900


# --- configuration ------------------------------------------------------------------

GOOD = """
data_dir = "/var/lib/smol-assist"
[cddis]
token = "abc"
[stations]
hourly = ["apo100usa", "WTZR00DEU"]
min_fresh = 2
"""


def write_config(tmp_path, text, mode=0o640):
    path = tmp_path / "fetch.toml"
    path.write_text(text)
    os.chmod(path, mode)
    return path


def test_config_good(tmp_path):
    config = load_config(write_config(tmp_path, GOOD))
    assert config.stations == ("APO100USA", "WTZR00DEU")
    assert config.min_fresh == 2
    assert config.base_url == "https://cddis.nasa.gov/archive/gnss/data"


@pytest.mark.parametrize("text, mode, message", [
    (GOOD, 0o644, "world-readable"),
    (GOOD, 0o660, "group/world-writable"),
    (GOOD + "extra = 1\n", 0o640, "unknown key"),
    (GOOD.replace('token = "abc"', ""), 0o640, "token is required"),
    (GOOD.replace("[cddis]", '[cddis]\nbase_url = "http://x"'), 0o640, "https"),
    (GOOD.replace("WTZR00DEU", "WTZR"), 0o640, "long station name"),
    (GOOD.replace("min_fresh = 2", "min_fresh = 3"), 0o640, "min_fresh"),
])
def test_config_refused(tmp_path, text, mode, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write_config(tmp_path, text, mode))


# --- archive client -----------------------------------------------------------------

def test_token_expiry():
    payload = base64.urlsafe_b64encode(json.dumps({"exp": 1790000000}).encode()).rstrip(b"=")
    assert cddis.token_expiry(f"h.{payload.decode()}.s") == 1790000000
    assert cddis.token_expiry("not-a-jwt") is None
    assert cddis.token_expiry("a.!!!.b") is None


def test_parse_listing():
    text = "A_MN.rnx.gz  123\nB_MN.rnx.gz 456\n# Total number of files = 2\n\n"
    assert cddis.parse_listing(text) == ["A_MN.rnx.gz", "B_MN.rnx.gz"]


def response(status, body=b"", headers=None, url="https://archive.test/data/x"):
    r = requests.Response()
    r.status_code = status
    r._content = body
    r._content_consumed = True
    r.headers.update(headers or {})
    r.url = url
    return r


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.headers = {}
        self.calls = []

    def get(self, url, headers=None, **kwargs):
        assert kwargs["allow_redirects"] is False
        self.calls.append((url, headers))
        return self.responses.pop(0)


def client(*responses):
    session = FakeSession(responses)
    return cddis.CddisClient("https://archive.test/data", "TOKEN", "ua", 5, session), session


def test_download_ok(tmp_path):
    body = gzip.compress(b"data")
    c, session = client(response(200, body, {"Last-Modified": "Sun, 20 Dec 2026 00:00:00 GMT"}))
    dl = c.download("a/b.gz", tmp_path)
    assert dl.status == "ok" and dl.path.read_bytes() == body and dl.last_modified == DAY354
    assert session.calls[0][1]["Authorization"] == "Bearer TOKEN"


def test_same_host_redirect_followed(tmp_path):
    c, session = client(response(302, headers={"Location": "/data/elsewhere.gz"}),
                        response(200, gzip.compress(b"x")))
    assert c.download("a.gz", tmp_path).status == "ok"
    assert session.calls[1][0] == "https://archive.test/data/elsewhere.gz"


@pytest.mark.parametrize("responses, error", [
    ([response(302, headers={"Location": "https://urs.earthdata.nasa.gov/oauth/authorize"})], cddis.AuthError),
    ([response(302, headers={"Location": "https://evil.test/x"})], cddis.FetchError),
    ([response(302, headers={"Location": "http://archive.test/x"})], cddis.FetchError),
    ([response(401)], cddis.AuthError),
    ([response(200, b"<html>login</html>")], cddis.AuthError),
    ([response(200, b"plain text")], cddis.FetchError),
    ([response(500)], cddis.FetchError),
])
def test_download_refused(tmp_path, responses, error):
    c, session = client(*responses)
    with pytest.raises(error):
        c.download("a.gz", tmp_path)
    assert list(tmp_path.iterdir()) == []                 # no partial file left
    # TRUST: the token never went to another host.
    assert all(url.startswith("https://archive.test/") for url, _ in session.calls)


def test_download_not_found_and_not_modified(tmp_path):
    c, _ = client(response(404), response(304))
    assert c.download("a.gz", tmp_path).status == "not_found"
    assert c.download("a.gz", tmp_path, "Sun, 20 Dec 2026 00:00:00 GMT").status == "not_modified"


def test_list_dir(tmp_path):
    c, session = client(response(200, b"X_MN.rnx.gz 10\n"), response(404))
    assert c.list_dir("hourly/2026/354/21", "*_MN.rnx.gz") == ["X_MN.rnx.gz"]
    assert session.calls[0][0] == "https://archive.test/data/hourly/2026/354/21/*_MN.rnx.gz?list"
    assert c.list_dir("hourly/2026/354/22", "*_MN.rnx.gz") is None


NTRIP = GOOD + """
[ntrip]
username = "u"
password = "p"
mountpoints = ["BCEP00BKG0", "BCEP00CAS0"]
"""


def test_config_ntrip(tmp_path):
    config = load_config(write_config(tmp_path, NTRIP))
    assert config.ntrip.host == "products.igs-ip.net" and config.ntrip.port == 443
    assert config.ntrip.mountpoints == ("BCEP00BKG0", "BCEP00CAS0")
    assert load_config(write_config(tmp_path, GOOD)).ntrip is None


@pytest.mark.parametrize("change, message", [
    (('password = "p"', ""), "username and password"),
    (('"BCEP00CAS0"', '"BCEP00BKG0"'), "twice"),
    (('"BCEP00CAS0"', '"../x"'), "mountpoint names"),
    (("[ntrip]", "[ntrip]\nhost = \"a b\""), "host name"),
])
def test_config_ntrip_refused(tmp_path, change, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write_config(tmp_path, NTRIP.replace(*change)))
