"""The reference client against a simulated receiver, gpsd and service."""

from __future__ import annotations

import argparse
import base64
import copy
import json
import time
from pathlib import Path

import pytest

from smol_assist import rinex_nav, rtcm, ubx_mga
from smol_assist.records import Param
from smol_assist.store import Store
from smol_assist_client import fetch, frames, inject, timesrc, validate
from smol_assist_client.receiver import Identity, Receiver
from smol_assist_client.transport import GpsdTransport

from .sim import SimGpsd, SimReceiver, SimService, SimTransport

FIXTURE = Path(__file__).resolve().parents[2] / "service/tests/fixtures/BRDC00IGS_R_20263530000_01D_MN_part.rnx"
NF = rinex_nav.parse(FIXTURE.read_text(), "rinex:part", 0)
NOW = sorted(e.ref for e in NF.ephemerides)[len(NF.ephemerides) // 2]


def make_store():
    s = Store()
    s.add_many(copy.deepcopy(NF.params + NF.ephemerides), NOW)
    # A GLONASS record as a stream gives it (FT, M present), valid now, and a BeiDou sv 40.
    g = next(x for x in NF.ephemerides if x.system == "glo")
    values = {**g.fields, "sv": 24, "_channel": g.fields["freq_channel"] + 7, "ft": 2, "m": 1,
              "tb": ((NOW + 3 * 3600) % 86400) // 900}
    payload = rtcm.Framer().feed(rtcm.encode(1020, values))[0]
    s.add_ephemeris(rtcm.to_records(payload, "ntrip:A", NOW, 18)[1][0], NOW)
    b = copy.deepcopy(next(x for x in NF.ephemerides if x.system == "bds" and x.sv > 5))
    b.sv, b.source = 40, "ntrip:A"
    s.add_ephemeris(b, NOW)
    s.add_param(Param("glo", "time_offset", {"na": 353, "tau_c": -1234, "tau_gps": -56, "n4": 8},
                      NOW - 3600, NOW + 86400, NOW, "ntrip:A", NOW), NOW)
    return s


@pytest.fixture
def clock(monkeypatch):
    """Our clock at t["now"] (tests move it), running on with the monotonic one, as a
    real clock does: the client compares the two to see a step."""
    t = {"now": NOW + 30}
    started = time.monotonic()
    monkeypatch.setattr(time, "time", lambda: t["now"] + (time.monotonic() - started))
    return t


@pytest.fixture
def trusted(monkeypatch):
    monkeypatch.setattr(timesrc, "from_chrony", lambda: timesrc.HostTime(True, 0.002, "test"))


def run_inject(service, gpsd, *extra):
    return inject.main(["--no-config", "--plain-http", "--server", service.url, "--gpsd", f"127.0.0.1:{gpsd.port}",
                        "--lat", "51.178860", "--lon", "-1.826176", "--height", "149", *extra])


# --- receiver helpers ---------------------------------------------------------------------------

def test_identity_fix_and_ackaiding():
    sim = SimReceiver(module="NEO-M9N", firmware="SPG 4.04", protocol="32.01")
    rx = Receiver(SimTransport(sim))
    ident = rx.identity()
    assert (ident.module, ident.firmware, ident.protocol, ident.family) == ("NEO-M9N", "SPG 4.04", "32.01", "M9")
    assert rx.fix()[0] is False
    assert rx.get_ackaiding() == 0
    rx.set_ackaiding(1)
    assert sim.ackaiding == 1 and rx.get_ackaiding() == 1


def test_what_each_family_takes():
    m9 = Identity("NEO-M9N", "SPG 4.04", "32.01", "", "")
    f10 = Identity("NEO-F10T", "", "", "", "")
    f9 = Identity("ZED-F9T", "TIM 2.20", "29.20", "", "")
    assert not m9.takes("bds", 40, "ephemeris") and m9.takes("bds", 37, "ephemeris") and m9.takes("glo", 3, "ephemeris")
    assert not f10.takes("glo", 3, "ephemeris") and not f10.takes("bds", 40, "ephemeris")
    assert f9.takes("bds", 40, "ephemeris") and f9.takes("glo", 3, "ephemeris")


def test_chrony_tracking_parsed():
    line = "A29FC87B,ntp1.example,2,1797879000.123,-0.000012,0.000003,0.000020,-12.3,0.001,0.02,0.004,0.0005,64.0,Normal"
    host = timesrc.parse_tracking(line)
    assert host.synchronised and host.accuracy_s == pytest.approx(0.000012 + 0.002 + 0.0005)
    assert not timesrc.parse_tracking(line.replace("Normal", "Not synchronised")).synchronised
    assert not timesrc.parse_tracking("garbage").synchronised


def test_gpsd_split_keeps_binary_and_json_apart():
    t = GpsdTransport.__new__(GpsdTransport)
    t.pending, t.json, t.raw = b"", [], b""
    frame = ubx_mga.frame(0x60, bytes(8))
    t._split(frame[:5])
    t._split(frame[5:] + b'{"class":"DEVICE","path":"/dev/gnss0"}\r\n' + frame + b'{"class":"AC')
    t._split(b'K"}\r\n')
    assert t.raw == frame + frame and [o["class"] for o in t.json] == ["DEVICE", "ACK"]


# --- inject, through gpsd ---------------------------------------------------------------------

def test_inject_end_to_end(clock, trusted):
    store = make_store()
    service = SimService(store, lambda: clock["now"] - 30)
    sim = SimReceiver()
    gpsd = SimGpsd(sim)
    assert run_inject(service, gpsd) == 0
    kinds = [(f[3], f[6]) for f in sim.mga]
    assert kinds[0] == (0x40, 0x10) and kinds[1] == (0x40, 0x01)       # time, then position
    assert sim.ackaiding == 0                                         # put back as found
    # the service got the rounded position only; the receiver got the precise one
    assert "lat=51.2&lon=-1.8&prec=1" in service.requests[0] and "content=fields" in service.requests[0]
    pos = sim.mga[1]
    assert int.from_bytes(pos[10:14], "little", signed=True) == 511788600
    # order: parameters before ephemerides within each constellation, GPS first
    ids = [f[3] for f in sim.mga[2:]]
    assert ids[0] == ubx_mga.MSG_ID["gps"] and ubx_mga.MSG_ID["glo"] in ids
    eph_types = [(f[3], f[6]) for f in sim.mga[2:]]
    gps = [t for t in eph_types if t[0] == 0]
    assert gps.index((0, 0x01)) > max(gps.index((0, 0x05)), gps.index((0, 0x06)))
    # every frame went through gpsd as one ?DEVICE line with the device's path
    devices = [line for line in gpsd.lines if line.startswith("?DEVICE=")]
    assert all(json.loads(line[8:])["path"] == "/dev/gnss0" for line in devices)


def test_frames_match_what_the_server_would_send(clock, trusted):
    store = make_store()
    service = SimService(store, lambda: clock["now"] - 30)
    sim = SimReceiver()
    assert run_inject(service, SimGpsd(sim)) == 0
    answer = fetch.fetch(fetch.Request(service.url, (), 51.18, -1.83, 2, ("ubx",), plain_http=True))
    server = {base64.b64decode(i.ubx) for i in fetch.items(answer) if i.ubx}
    sent = set(sim.mga[2:])
    assert sent <= server and len(sent) >= len(server) - 1


def test_nothing_when_the_receiver_has_a_fix(clock, trusted):
    service = SimService(make_store(), lambda: clock["now"])
    sim = SimReceiver(has_fix=True)
    assert run_inject(service, SimGpsd(sim)) == 0
    assert sim.mga == [] and service.requests == []


def test_nothing_without_trusted_time(clock, monkeypatch):
    monkeypatch.setattr(timesrc, "from_chrony", lambda: timesrc.HostTime(False, float("inf"), "test"))
    service = SimService(make_store(), lambda: clock["now"])
    sim = SimReceiver()
    assert run_inject(service, SimGpsd(sim)) == 3
    assert sim.mga == []


def test_stale_answer_refused(clock, trusted):
    service = SimService(make_store(), lambda: clock["now"] - 3600)
    sim = SimReceiver()
    assert run_inject(service, SimGpsd(sim)) == 4
    assert sim.mga == []


def test_m9_gets_no_bds_above_37(clock, trusted):
    service = SimService(make_store(), lambda: clock["now"])
    sim = SimReceiver(module="NEO-M9N", firmware="SPG 4.04", protocol="32.01")
    assert run_inject(service, SimGpsd(sim)) == 0
    bds = [f for f in sim.mga if f[3] == 0x03 and f[6] == 0x01]
    assert bds and all(f[8] <= 37 for f in bds)


def test_lost_acks_reported(clock, trusted):
    service = SimService(make_store(), lambda: clock["now"])
    sim = SimReceiver(drop_acks_for={ubx_mga.MSG_ID["gal"]})
    assert run_inject(service, SimGpsd(sim), "--ack-timeout", "0.2") == 1


def test_dry_run_touches_no_receiver(clock, trusted, capsys):
    service = SimService(make_store(), lambda: clock["now"])
    assert inject.main(["--no-config", "--plain-http", "--server", service.url, "--dry-run", "--time-accuracy", "0.01"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines and all(len(line.split()) >= 2 for line in lines)


# --- validate ---------------------------------------------------------------------------------

def test_validate_passes_on_the_real_encoder(clock):
    service = SimService(make_store(), lambda: clock["now"])
    assert validate.main(["--no-config", "--plain-http", "--server", service.url, "--lat", "51.2", "--lon", "-1.8", "--no-pyubx2"]) == 0


def test_validate_catches_a_wrong_frame():
    store = make_store()
    from smol_assist import assist
    body = assist.build(store, assist.parse_query({"content": "fields,ubx"}), NOW)
    items = [i for i in fetch.items(body) if i.ubx]
    good = items[0]
    assert validate.check_item(good) == []
    frame = bytearray(base64.b64decode(good.ubx))
    frame[20] ^= 0x01                                       # one bit of the payload...
    body_ = bytes(frame[2:-2])
    frame[-2:] = ubx_mga.checksum(body_)                    # ...with a valid checksum
    bad = copy.copy(good)
    bad.ubx = base64.b64encode(bytes(frame)).decode()
    problems = validate.check_item(bad)
    assert any("in the frame" in p for p in problems) and any("locally built" in p for p in problems)
    broken = copy.copy(good)
    broken.ubx = base64.b64encode(base64.b64decode(good.ubx)[:-1] + b"\0").decode()
    assert "not exactly one valid UBX frame" in validate.check_item(broken)[0]


def test_validate_inject_sends_the_servers_frames(clock, trusted, monkeypatch):
    service = SimService(make_store(), lambda: clock["now"])
    sim = SimReceiver()
    gpsd = SimGpsd(sim)
    assert validate.main(["--no-config", "--plain-http", "--server", service.url, "--lat", "51.2", "--lon", "-1.8", "--no-pyubx2",
                          "--inject", "--gpsd", f"127.0.0.1:{gpsd.port}"]) == 0
    answer = fetch.fetch(fetch.Request(service.url, (), 51.2, -1.8, 1, ("ubx",), plain_http=True))
    server = {base64.b64decode(i.ubx) for i in fetch.items(answer) if i.ubx}
    assert set(sim.mga[2:]) == server


def test_device_transport_on_a_pty():
    import os
    from smol_assist_client.transport import DeviceTransport
    master, slave = os.openpty()
    path = os.ttyname(slave)
    t = DeviceTransport(path)
    try:
        frame = ubx_mga.frame(0x04, b"", cls=0x0A)
        t.send(frame)
        assert os.read(master, 100) == frame                 # raw mode: bytes unchanged
        os.write(master, b"\xb5\x62\x0a\x04")
        assert t.read(1.0) == b"\xb5\x62\x0a\x04"
    finally:
        t.close()
        os.close(master)
        os.close(slave)


class SlowTransport(SimTransport):
    """Answers arrive `delay` s after the write, as through a slow, polled link."""

    def __init__(self, rx, delay):
        super().__init__(rx)
        self.delay, self.queue = delay, []

    def send(self, frame):
        super().send(frame)
        self.queue.append((time.monotonic() + self.delay, self.rx.take_output()))

    def read(self, timeout):
        end = time.monotonic() + timeout
        while True:
            now = time.monotonic()
            ready = [b for t, b in self.queue if t <= now]
            if ready:
                self.queue = [(t, b) for t, b in self.queue if t > now]
                return b"".join(ready)
            if now >= end:
                return b""
            time.sleep(min(0.01, end - now))


def _eph_frames(n):
    return [(f"GPS ephemeris sv {sv}", ubx_mga.frame(0x00, bytes((1, 0, sv, 0)) + bytes(64)))
            for sv in range(1, n + 1)]


def test_window_overlaps_slow_acks():
    for window, most in ((1, None), (4, 0.7)):
        rx = SimReceiver()
        rx.ackaiding, rx.knows_time = 1, True
        started = time.monotonic()
        report = Receiver(SlowTransport(rx, 0.1)).send_assistance(_eph_frames(12), 1.0, window=window)
        elapsed = time.monotonic() - started
        assert report.accepted == 12 and report.sent == 12 and not report.unacknowledged
        assert len(report.timings) == 12 and all(0.09 < t < 0.5 for _, _, t in report.timings)
        if most is None:
            assert elapsed >= 1.2                       # stop and wait: one delay per frame
        else:
            assert elapsed < most                       # four in flight


def test_late_ack_counted_once():
    rx = SimReceiver()
    rx.ackaiding, rx.knows_time = 1, True
    report = Receiver(SlowTransport(rx, 0.3)).send_assistance(_eph_frames(3), 0.2, retries=1)
    # Each written twice (the first ACK came after the timeout), each counted once.
    assert report.sent == 6 and report.accepted == 3 and not report.unacknowledged
    assert [w for _, w, _ in report.timings] == [2, 2, 2]


# --- configuration --------------------------------------------------------------------------

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy/client.toml.example"


def _settings(*argv):
    from smol_assist_client import config
    p = argparse.ArgumentParser()
    config.add_arguments(p)
    return config.from_arguments(p.parse_args(list(argv)))


def _write(tmp_path, text, mode=0o600):
    path = tmp_path / "client.toml"
    path.write_text(text)
    path.chmod(mode)
    return str(path)


def test_example_config_loads(tmp_path):
    s = _settings("--config", _write(tmp_path, EXAMPLE.read_text()))
    assert (s.mode, s.gpsd, s.device, s.server) == ("gpsd", "127.0.0.1:2947", None, "https://assist.example.org")
    assert s.position == (51.178860, -1.826176, 149.0, 50.0)
    assert (s.precision, s.window, s.transit_s, s.ack_timeout_s) == (1, 2, 0.2, 1.5)


def test_mode_defaults_and_serial_needs_a_device(tmp_path):
    from smol_assist_client import config
    s = _settings("--server", "https://a.example", "--config",
                  _write(tmp_path, '[receiver]\nmode = "serial"\ndevice = "/dev/ttyACM0"\n'))
    assert (s.window, s.transit_s, s.device) == (1, 0.05, "/dev/ttyACM0")
    with pytest.raises(config.ConfigError, match="serial mode needs the device"):
        _settings("--server", "https://a.example", "--config", _write(tmp_path, '[receiver]\nmode = "serial"\n'))
    s = _settings("--no-config", "--server", "https://a.example", "--serial", "/dev/ttyUSB0", "--window", "3")
    assert (s.mode, s.device, s.window) == ("serial", "/dev/ttyUSB0", 3)


def test_precision_none_sends_no_position(clock, trusted, tmp_path):
    store = make_store()
    service = SimService(store, lambda: clock["now"] - 30)
    sim = SimReceiver()
    path = _write(tmp_path, '[position]\nlatitude = 51.178860\nlongitude = -1.826176\n'
                            'height_m = 149\n[privacy]\nprecision = "none"\n')
    assert inject.main(["--config", path, "--plain-http", "--server", service.url,
                        "--gpsd", f"127.0.0.1:{SimGpsd(sim).port}"]) == 0
    assert "lat=" not in service.requests[0] and "prec=" not in service.requests[0]
    assert int.from_bytes(sim.mga[1][10:14], "little", signed=True) == 511788600   # the receiver still gets it
    with pytest.raises(ValueError):
        fetch.Request(service.url, (), 51.2, -1.8, None, plain_http=True).url()                      # never unrounded


def test_config_refused(tmp_path):
    from smol_assist_client import config
    for text, why in (('[receiver]\nmode = "usb"\n', "mode"),
                      ('[position]\nlatitude = 91\nlongitude = 0\n', "latitude"),
                      ('[position]\nlatitude = 51.2\n', "together"),
                      ('[privacy]\nprecision = 7\n', "precision"),
                      ('[pacing]\nwindow = 0\n', "window"),
                      ('[receiver]\nbaud = 38400\n', "baud"),
                      ('[position]\nalt = 3\n', "unknown key"),
                      ('[extra]\n', "unknown section")):
        with pytest.raises(config.ConfigError, match=why):
            _settings("--server", "https://a.example", "--config", _write(tmp_path, text))
    with pytest.raises(config.ConfigError, match="writable"):
        _settings("--config", _write(tmp_path, "", mode=0o666))


def test_command_line_overrides_the_file(tmp_path):
    s = _settings("--config", _write(tmp_path, EXAMPLE.read_text()), "--precision", "0", "--transit", "0.5",
                  "--lat", "51.5", "--lon", "-0.1")
    assert (s.precision, s.transit_s, s.latitude, s.height_m) == (0, 0.5, 51.5, 149.0)


def test_no_default_service_and_plain_http_to_this_host_only(tmp_path):
    from smol_assist_client import config
    with pytest.raises(config.ConfigError, match="no service"):
        _settings("--no-config")
    with pytest.raises(config.ConfigError, match="plain_http"):
        _settings("--no-config", "--server", "http://127.0.0.1:8000")
    for url in ("http://192.0.2.1:8000", "http://127.example.org", "http://localhost.example.org",
                "http://[2001:db8::1]:8000"):
        with pytest.raises(config.ConfigError, match="only to this host"):
            _settings("--no-config", "--plain-http", "--server", url)
    for url in ("http://127.0.0.1:8000", "http://127.1.2.3", "http://[::1]:8000", "http://localhost:8000/"):
        assert _settings("--no-config", "--plain-http", "--server", url).server == url.rstrip("/")
    for url in ("ftp://example.org", "https://user:pw@example.org", "https://example.org/?x=1", "example.org"):
        with pytest.raises(config.ConfigError):
            _settings("--no-config", "--server", url)
    s = _settings("--config", _write(tmp_path, '[service]\nserver = "http://[::1]:8000"\nplain_http = true\n'))
    assert (s.server, s.plain_http) == ("http://[::1]:8000", True)


def test_redirects_not_followed():
    import http.server
    import threading

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(301)
            self.send_header("Location", "http://192.0.2.1/smol/assist/api/v1/assist")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(fetch.FetchError, match="redirected"):
            fetch.fetch(fetch.Request(f"http://127.0.0.1:{server.server_port}", plain_http=True))
    finally:
        server.shutdown()


# --- the unit's every-minute runs: state ------------------------------------------------------

def test_every_minute_fetches_only_on_reset_or_when_due(clock, trusted, tmp_path):
    from smol_assist_client import state
    path = tmp_path / "state.json"
    service = SimService(make_store(), lambda: clock["now"] - 30)
    sim = SimReceiver()
    gpsd = SimGpsd(sim)
    assert run_inject(service, gpsd, "--state", str(path)) == 0      # first run: fetch
    assert len(service.requests) == 1 and path.stat().st_mode & 0o777 == 0o600
    assert "lat" not in path.read_text()                              # times only
    for _ in range(3):                                                # no fix, a minute apart: nothing
        clock["now"] += 60
        sim.msss += 60000
        assert run_inject(service, SimGpsd(sim), "--state", str(path)) == 0
    assert len(service.requests) == 1
    clock["now"] += 30                                                # the receiver is reset
    sim.msss = 2000
    assert run_inject(service, SimGpsd(sim), "--state", str(path)) == 0
    assert len(service.requests) == 2
    saved = state.load(path)                                          # then due again at expires
    clock["now"] = max(saved.expires, saved.assisted + state.RETRY_AFTER_ASSIST) + 1
    sim.msss += int((clock["now"] - saved.assisted) * 1000)
    assert run_inject(service, SimGpsd(sim), "--state", str(path)) == 0
    assert len(service.requests) == 3


def test_failed_fetch_waits_unless_the_receiver_is_reset(clock, trusted, tmp_path):
    from smol_assist_client import state
    path = tmp_path / "state.json"
    service = SimService(make_store(), lambda: clock["now"] - 3600)   # stale answers: a failure
    sim = SimReceiver()
    assert run_inject(service, SimGpsd(sim), "--state", str(path)) == 4
    clock["now"] += 60
    sim.msss += 60000
    assert run_inject(service, SimGpsd(sim), "--state", str(path)) == 0 and len(service.requests) == 1
    sim.msss = 1000                                                   # reset: try at once
    assert run_inject(service, SimGpsd(sim), "--state", str(path)) == 4 and len(service.requests) == 2
    clock["now"] += state.RETRY_AFTER_FAILURE + 1                     # and after the wait
    sim.msss += (state.RETRY_AFTER_FAILURE + 1) * 1000
    assert run_inject(service, SimGpsd(sim), "--state", str(path)) == 4 and len(service.requests) == 3


def test_state_decisions():
    from smol_assist_client.state import State, decide, after_failure
    assert decide(State(), 1000, 900)[0]
    s = State(receiver_start=900, assisted=1000, expires=4000)
    assert not decide(s, 1300, 900)[0] and decide(s, 4001, 900)[0] and decide(s, 1300, 1200)[0]
    f = after_failure(s, 900, 2000, 900)                              # Retry-After longer than the wait
    assert not decide(f, 2600, 900)[0] and decide(f, 2901, 900)[0]
    assert State() == __import__("smol_assist_client.state").state.load(None)


# --- the watcher ------------------------------------------------------------------------------

def _watch_settings(*argv):
    from smol_assist_client import config
    p = argparse.ArgumentParser()
    config.add_arguments(p)
    return config.from_arguments(p.parse_args(["--no-config", "--plain-http", "--lat", "51.178860",
                                               "--lon", "-1.826176", "--height", "149", *argv]))


@pytest.fixture
def quick(monkeypatch):
    from smol_assist_client import watch
    monkeypatch.setattr(watch, "HOLD_S", 0.3)
    monkeypatch.setattr(watch, "RECHECK_S", 0.6)
    monkeypatch.setattr(watch, "POLL_S", 0.1)
    return watch


def _step_for(w, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        w.step(0.05)


def test_watch_gpsd_assists_after_the_fix_is_lost(clock, trusted, quick, tmp_path):
    service = SimService(make_store(), lambda: clock["now"] - 30)
    sim = SimReceiver(has_fix=True)
    gpsd = SimGpsd(sim)
    s = _watch_settings("--server", service.url, "--gpsd", f"127.0.0.1:{gpsd.port}")
    w = quick.Watcher(s, tmp_path / "state.json")
    try:
        _step_for(w, 1.0)                                     # a fix: nothing sent, nothing fetched
        assert w.fix is True and w.checks == 0 and service.requests == [] and sim.received == []
        sim.has_fix, sim.msss = False, 1000                   # cold boot
        _step_for(w, 0.15)
        assert w.checks == 0                                  # not before HOLD_S
        _step_for(w, 0.4)
        assert w.checks == 1 and len(service.requests) == 1 and sim.mga
        _step_for(w, 1.5)                                     # still no fix: checked again, not fetched
        assert w.checks >= 2 and len(service.requests) == 1
        mon_ver = [f for f in sim.received if f[2:4] == bytes((0x0A, 0x04))]
        nav_status = [f for f in sim.received if f[2:4] == bytes((0x01, 0x03))]
        assert len(mon_ver) == 1 and len(nav_status) == w.checks   # identity asked once
        sim.has_fix = True
        _step_for(w, 0.3)
        assert w.fix is True
        checks = w.checks
        _step_for(w, 1.0)
        assert w.checks == checks
    finally:
        w.close()


def test_watch_gpsd_lost_raises_for_a_retry(clock, trusted, quick, tmp_path):
    from smol_assist_client.transport import TransportError
    sim = SimReceiver(has_fix=True)
    gpsd = SimGpsd(sim)
    w = quick.Watcher(_watch_settings("--server", "http://127.0.0.1:9", "--gpsd", f"127.0.0.1:{gpsd.port}"), None)
    _step_for(w, 0.3)
    gpsd.stop()
    with pytest.raises((TransportError, OSError)):
        _step_for(w, 1.0)
    w.close()


def test_watch_backs_off_and_comes_back(quick):
    from smol_assist_client.transport import TransportError
    pauses = []

    class Fake:
        def next(self, timeout):
            return True

        def close(self):
            pass

    class W(quick.Watcher):
        opens = 0

        def _open(self):
            W.opens += 1
            if W.opens <= 4:
                raise TransportError("no gpsd")
            if W.opens == 5:
                return Fake()
            raise KeyboardInterrupt                           # end the test

        def step(self, timeout=1.0):
            super().step(timeout)
            self.close()                                      # reopen each step, to see the sequence

    w = W(_watch_settings("--server", "http://127.0.0.1:9"), None, sleep=pauses.append)
    with pytest.raises(KeyboardInterrupt):
        w.run_forever()
    assert pauses == [1.0, 2.0, 4.0, 8.0]


def test_watch_serial_holds_the_device_and_spots_a_reset(clock, trusted, quick, tmp_path):
    import os
    import threading
    master, slave = os.openpty()
    path = os.ttyname(slave)
    sim = SimReceiver(module="NEO-M9N", firmware="SPG 4.04", protocol="32.01", has_fix=True)
    running = True

    def pump():                                               # the pty's far end is the receiver
        import select
        while running:
            r, _, _ = select.select([master], [], [], 0.02)
            if r:
                try:
                    sim.write(os.read(master, 65536))
                except OSError:
                    return
            out = sim.take_output()
            if out:
                os.write(master, out)

    threading.Thread(target=pump, daemon=True).start()
    service = SimService(make_store(), lambda: clock["now"] - 30)
    w = quick.Watcher(_watch_settings("--server", service.url, "--serial", path), tmp_path / "state.json")
    try:
        _step_for(w, 0.6)
        assert w.fix is True and service.requests == []
        if os.geteuid() != 0:                                 # TIOCEXCL does not stop root
            with pytest.raises(OSError):
                os.open(path, os.O_RDWR | os.O_NOCTTY)        # held exclusively
        sim.has_fix, sim.msss = False, 500                    # reset
        _step_for(w, 1.2)
        assert len(service.requests) == 1 and any(f[3] == 0x00 for f in sim.mga)
    finally:
        running = False
        w.close()
        os.close(master)
        os.close(slave)


# --- what an assistance session takes and what follows (review items 10 to 15) ----------------

class Picky(SimReceiver):
    """A receiver that loses the first `lose` ACKs of MGA-INI-TIME_UTC, answers the time
    with `time_code` (0: taken), and refuses every ephemeris with `eph_code` (0: taken)."""

    def __init__(self, lose=0, time_code=0, eph_code=0, **kw):
        super().__init__(**kw)
        self.lose, self.time_code, self.eph_code = lose, time_code, eph_code
        self.written: list[bytes] = []

    def _handle(self, cls, msg_id, payload):
        if cls != 0x13:
            return super()._handle(cls, msg_id, payload)
        self.written.append(ubx_mga.frame(msg_id, payload))
        is_time = msg_id == 0x40 and payload[0] == 0x10
        code = self.time_code if is_time else (self.eph_code if msg_id != 0x40 and payload[0] == 0x01 else 0)
        if is_time and self.lose:
            self.lose -= 1
            return
        if code:
            if self.ackaiding:
                self._reply(0x13, 0x60, bytes((0, 0, code, msg_id)) + payload[:4])
            return
        return super()._handle(cls, msg_id, payload)


def _times(frames):
    return [f for f in frames if f[3] == 0x40 and f[6] == 0x10]


def test_time_built_again_for_each_write(clock):
    sim = Picky(lose=1)
    sim.ackaiding = 1
    host = timesrc.HostTime(True, 0.002, "test")
    report = inject.inject(Receiver(SimTransport(sim)), [], host, 18, None, 0.3, 1, 0.05)
    first, second = _times(sim.written)
    assert report.stopped is None and "INI-TIME_UTC" in report.taken
    assert first != second                                   # not the same bytes again
    # ... and the second carries the later time (payload: hour 8, minute 9, second 10, ns 12-15)
    ns = lambda f: ((f[6 + 8] * 60 + f[6 + 9]) * 60 + f[6 + 10]) * 10**9 + int.from_bytes(f[6 + 12:6 + 16], "little")
    assert ns(second) > ns(first)


@pytest.mark.parametrize("picky,why", [
    (dict(time_code=5), "refused the time: receiver not ready (5)"),
    (dict(lose=9), "did not acknowledge the time"),
])
def test_no_ephemerides_without_the_time(clock, picky, why):
    sim = Picky(**picky)
    sim.ackaiding = 1
    host = timesrc.HostTime(True, 0.002, "test")
    eph = [("GPS ephemeris sv 1", ubx_mga.frame(0x00, bytes((1, 0, 1, 0)) + bytes(64)))]
    report = inject.inject(Receiver(SimTransport(sim)), eph, host, 18, None, 0.2, 1, 0.05)
    assert why in report.stopped
    assert all(f[3] == 0x40 for f in sim.written)            # no ephemeris written


def test_a_clock_step_stops_the_session(clock):
    sim = Picky()
    sim.ackaiding = 1
    host = timesrc.HostTime(True, 0.002, "test")
    clock["now"] += 1.0                                      # stepped a second after the check
    report = inject.inject(Receiver(SimTransport(sim)), [], host, 18, None, 0.2, 1, 0.05)
    assert "moved 1000 ms" in report.stopped and sim.written == []


@pytest.mark.parametrize("eph_code,wait", [(2, 3600), (5, 300)])
def test_no_ephemeris_taken_is_a_failure(clock, trusted, tmp_path, eph_code, wait):
    from smol_assist_client import state
    path = tmp_path / "state.json"
    service = SimService(make_store(), lambda: clock["now"] - 30)
    sim = Picky(eph_code=eph_code)
    assert run_inject(service, SimGpsd(sim), "--state", str(path)) == 1
    saved = state.load(path)
    assert saved.assisted is None and saved.failed is not None    # not remembered as assisted
    assert max(state.RETRY_AFTER_FAILURE, saved.retry_after or 0) == wait
    for step, status, fetched in ((wait - 30, 0, 1), (60, 1, 2)):   # waits, then tries again
        clock["now"] += step
        sim.msss += step * 1000
        assert run_inject(service, SimGpsd(sim), "--state", str(path)) == status
        assert len(service.requests) == fetched


def test_some_ephemerides_taken_is_assisted():
    from smol_assist_client.receiver import SendReport
    r = SendReport(taken=["INI-TIME_UTC", "GPS utc", "GPS ephemeris sv 3"], refused=[("GPS ephemeris sv 4", 5, "x")])
    assert inject.outcome(r, 2) == (True, None, "1 of 2 ephemerides taken")
    assert inject.outcome(SendReport(taken=["INI-TIME_UTC"]), 0)[0] is False


def test_watch_dropouts_stay_out_of_the_journal(clock, trusted, quick, tmp_path, monkeypatch):
    notices = []
    monkeypatch.setattr(quick, "log", lambda *parts, **kw: notices.append(" ".join(map(str, parts))))
    monkeypatch.setattr(quick, "debug", lambda *parts: None)
    service = SimService(make_store(), lambda: clock["now"] - 30)
    sim = SimReceiver(has_fix=True)
    gpsd = SimGpsd(sim)
    w = quick.Watcher(_watch_settings("--server", service.url, "--gpsd", f"127.0.0.1:{gpsd.port}"),
                      tmp_path / "state.json")
    try:
        _step_for(w, 0.4)
        assert notices == ["the receiver has a fix"]
        for _ in range(3):                                    # dropouts shorter than HOLD_S
            sim.has_fix = False
            _step_for(w, 0.15)
            sim.has_fix = True
            _step_for(w, 0.2)
        assert notices == ["the receiver has a fix"] and w.checks == 0 and service.requests == []
        sim.has_fix, sim.msss = False, 1000                   # a real loss: reported, checked
        _step_for(w, 0.6)
        assert w.checks == 1 and any("no fix for" in n for n in notices)
        sim.has_fix = True
        _step_for(w, 0.3)
        assert notices[-1] == "the receiver has a fix"
    finally:
        w.close()
