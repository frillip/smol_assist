"""The client's settings: a TOML file (/etc/smol-assist/client.toml), then the command line.

deploy/client.toml.example documents every key. Keys left out take the defaults
below; some defaults depend on the receiver mode (window and transit). A command-
line option overrides the file for that run.
"""

from __future__ import annotations

import argparse
import math
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path

try:
    import tomllib                      # Python 3.11+
except ModuleNotFoundError:             # pragma: no cover - older Pythons
    try:
        import tomli as tomllib         # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None                  # type: ignore[assignment]

from . import fetch

DEFAULT_CONFIG_PATH = Path("/etc/smol-assist/client.toml")
DEFAULT_GPSD = "127.0.0.1:2947"
SYSTEMS = ("gps", "glo", "gal", "bds", "qzss")

# Per receiver mode. gpsd: measured through an Intel E810's GNSS path, where each
# MGA-ACK is held back until the next write or about a second, so two frames are kept
# in flight; the time message's way through it is taken as up to 0.2 s. serial: stop
# and wait (u-blox's advice) and a direct line.
MODE_DEFAULTS = {
    "gpsd": {"window": 2, "transit_s": 0.2},
    "serial": {"window": 1, "transit_s": 0.05},
}

KEYS = {
    "receiver": {"mode", "gpsd", "device", "baud"},
    "position": {"latitude", "longitude", "height_m", "accuracy_m"},
    "privacy": {"precision"},
    "service": {"server", "plain_http", "gnss"},
    "pacing": {"window", "transit_s", "ack_timeout_s"},
    "time": {"accuracy_s"},
}


class ConfigError(Exception):
    """The configuration file is missing, unsafe or malformed, or the settings conflict."""


@dataclass
class Settings:
    mode: str = "gpsd"
    gpsd: str = DEFAULT_GPSD
    device: str | None = None
    baud: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    height_m: float = 0.0
    accuracy_m: float = 100.0
    precision: int | None = 1           # None: no position sent to the service
    server: str | None = None           # required: there is no default service
    plain_http: bool = False
    gnss: tuple[str, ...] = ()
    window: int | None = None           # None: the mode's default
    transit_s: float | None = None
    ack_timeout_s: float = 1.5
    time_accuracy_s: float | None = None
    source: str = "defaults"
    notes: list[str] = field(default_factory=list)

    def resolved(self) -> "Settings":
        """With the mode's defaults filled in, and checked as a whole."""
        out = replace(self)
        defaults = MODE_DEFAULTS[out.mode]
        if out.window is None:
            out.window = defaults["window"]
        if out.transit_s is None:
            out.transit_s = defaults["transit_s"]
        if out.mode == "serial" and not out.device:
            raise ConfigError("serial mode needs the device ([receiver] device, or --serial DEVICE)")
        if out.mode == "gpsd" and out.baud is not None:
            raise ConfigError("[receiver] baud is for serial mode only")
        if (out.latitude is None) != (out.longitude is None):
            raise ConfigError("give latitude and longitude together")
        if not out.server:
            raise ConfigError("no service: set [service] server (or --server), e.g. https://assist.example.org, "
                              "or http://127.0.0.1:8000 with plain_http = true")
        try:
            out.server = fetch.check_server(out.server, out.plain_http)
        except fetch.FetchError as exc:
            raise ConfigError(str(exc)) from exc
        return out

    @property
    def position(self) -> tuple[float, float, float, float] | None:
        """(lat, lon, height above the ellipsoid, accuracy), for MGA-INI-POS_LLH."""
        if self.latitude is None:
            return None
        return self.latitude, self.longitude, self.height_m, self.accuracy_m

    def describe(self) -> str:
        where = self.gpsd + (f" {self.device}" if self.device else "") if self.mode == "gpsd" \
            else f"{self.device}" + (f" at {self.baud} baud" if self.baud else "")
        sent = "no position" if self.precision is None or self.latitude is None \
            else f"position to {self.precision} decimal{'s' if self.precision != 1 else ''}"
        return (f"{self.mode} {where}; service {self.server} gets {sent}; "
                f"window {self.window}, transit {self.transit_s} s")


# --- the file ------------------------------------------------------------------------------------

def load(path: str | Path) -> Settings:
    """Read and check the configuration file."""
    path = Path(path)
    if tomllib is None:
        raise ConfigError("reading the configuration needs Python 3.11+ (tomllib) or the tomli package")
    try:
        mode = path.stat().st_mode
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    # It decides what is written to the receiver: nobody else may change it.
    if mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ConfigError(f"{path} must not be group- or world-writable (chmod 0600)")
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    unknown = set(doc) - set(KEYS)
    if unknown:
        raise ConfigError(f"{path}: unknown section(s) {', '.join(sorted(unknown))}")
    for name, allowed in KEYS.items():
        table = doc.get(name, {})
        if not isinstance(table, dict):
            raise ConfigError(f"{path}: [{name}] must be a table")
        extra = set(table) - allowed
        if extra:
            raise ConfigError(f"{path}: unknown key(s) in [{name}]: {', '.join(sorted(extra))}")

    s = Settings(source=str(path))
    r, p, v, svc, pace, t = (doc.get(k, {}) for k in ("receiver", "position", "privacy", "service",
                                                      "pacing", "time"))
    if "mode" in r:
        s.mode = _choice(r["mode"], ("gpsd", "serial"), "[receiver] mode")
    if "gpsd" in r:
        s.gpsd = _address(r["gpsd"], "[receiver] gpsd")
    if "device" in r:
        s.device = _text(r["device"], "[receiver] device") or None
    if "baud" in r:
        s.baud = _integer(r["baud"], "[receiver] baud", 1200, 4_000_000)
    if "latitude" in p:
        s.latitude = _number(p["latitude"], "[position] latitude", -90, 90)
    if "longitude" in p:
        s.longitude = _number(p["longitude"], "[position] longitude", -180, 180)
    if "height_m" in p:
        s.height_m = _number(p["height_m"], "[position] height_m", -500, 10_000)
    if "accuracy_m" in p:
        s.accuracy_m = _number(p["accuracy_m"], "[position] accuracy_m", 0.01, 1_000_000)
    if "precision" in v:
        s.precision = precision(v["precision"], "[privacy] precision")
    if "server" in svc:
        s.server = _text(svc["server"], "[service] server")
    if "plain_http" in svc:
        if not isinstance(svc["plain_http"], bool):
            raise ConfigError("[service] plain_http must be true or false")
        s.plain_http = svc["plain_http"]
    if "gnss" in svc:
        s.gnss = systems(svc["gnss"], "[service] gnss")
    if "window" in pace:
        s.window = _integer(pace["window"], "[pacing] window", 1, 8)
    if "transit_s" in pace:
        s.transit_s = _number(pace["transit_s"], "[pacing] transit_s", 0, 10)
    if "ack_timeout_s" in pace:
        s.ack_timeout_s = _number(pace["ack_timeout_s"], "[pacing] ack_timeout_s", 0.1, 30)
    if "accuracy_s" in t:
        s.time_accuracy_s = _number(t["accuracy_s"], "[time] accuracy_s", 0, 10)
    if s.latitude is not None and "height_m" not in p:
        s.notes.append("[position] height_m not given: 0 m above the ellipsoid sent to the receiver")
    return s


# --- the command line ---------------------------------------------------------------------------

def add_arguments(p: argparse.ArgumentParser) -> None:
    """The options inject and validate share. Each overrides the configuration file."""
    p.add_argument("--config", help=f"configuration file (default {DEFAULT_CONFIG_PATH}, if it exists)")
    p.add_argument("--no-config", action="store_true", help="ignore the configuration file")
    g = p.add_argument_group("receiver (default: through gpsd at 127.0.0.1:2947)")
    m = g.add_mutually_exclusive_group()
    m.add_argument("--gpsd", metavar="HOST:PORT", help="through gpsd")
    m.add_argument("--serial", metavar="DEVICE", help="the device itself (nothing else may have it open)")
    g.add_argument("--device", help="gpsd mode: which of gpsd's devices; serial mode: as --serial")
    g.add_argument("--baud", type=int, help="serial mode on a UART: its speed")
    g = p.add_argument_group("position (to the receiver only)")
    g.add_argument("--lat", type=float, help="latitude, degrees")
    g.add_argument("--lon", type=float, help="longitude, degrees")
    g.add_argument("--height", type=float, help="height above the WGS84 ellipsoid (not MSL), metres")
    g.add_argument("--accuracy", type=float, help="how far the true position may be, metres (default 100)")
    g = p.add_argument_group("privacy")
    g.add_argument("--precision", help="decimals of the position sent to the service, 0-6, or 'none' (default 1)")
    g = p.add_argument_group("service")
    g.add_argument("--server", help="the smol-assist service, e.g. https://assist.example.org (required)")
    g.add_argument("--plain-http", action="store_true", help="allow http:// to a service on this host")
    g.add_argument("--gnss", help="constellations, e.g. gps,gal,bds (default: all the receiver takes)")
    g = p.add_argument_group("pacing")
    g.add_argument("--window", type=int, help="frames written ahead of their MGA-ACKs (default 2 gpsd, 1 serial)")
    g.add_argument("--transit", type=float,
                   help="seconds added to the time accuracy for the time message's way (default 0.2 gpsd, 0.05 serial)")
    g.add_argument("--ack-timeout", type=float, help="seconds to wait for each MGA-ACK (default 1.5)")
    g = p.add_argument_group("time")
    g.add_argument("--time-accuracy", type=float, help="trust this host's clock to this many seconds, not chrony")


def from_arguments(args: argparse.Namespace) -> Settings:
    """The configuration file (if any), then the command line, resolved."""
    path = None if args.no_config else (args.config or (DEFAULT_CONFIG_PATH if DEFAULT_CONFIG_PATH.exists() else None))
    s = load(path) if path else Settings()
    if args.gpsd:
        s.mode, s.gpsd, s.baud = "gpsd", _address(args.gpsd, "--gpsd"), None
    if args.serial:
        s.mode, s.device = "serial", args.serial
    if args.device:
        s.device = args.device
    if args.baud is not None:
        s.baud = _integer(args.baud, "--baud", 1200, 4_000_000)
    if args.lat is not None or args.lon is not None:
        if args.lat is None or args.lon is None:
            raise ConfigError("give --lat and --lon together")
        s.latitude = _number(args.lat, "--lat", -90, 90)
        s.longitude = _number(args.lon, "--lon", -180, 180)
    if args.height is not None:
        s.height_m = _number(args.height, "--height", -500, 10_000)
    if args.accuracy is not None:
        s.accuracy_m = _number(args.accuracy, "--accuracy", 0.01, 1_000_000)
    if args.precision is not None:
        s.precision = precision(args.precision, "--precision")
    if args.server:
        s.server = args.server
    if args.plain_http:
        s.plain_http = True
    if args.gnss is not None:
        s.gnss = systems([g for g in args.gnss.split(",") if g], "--gnss")
    if args.window is not None:
        s.window = _integer(args.window, "--window", 1, 8)
    if args.transit is not None:
        s.transit_s = _number(args.transit, "--transit", 0, 10)
    if args.ack_timeout is not None:
        s.ack_timeout_s = _number(args.ack_timeout, "--ack-timeout", 0.1, 30)
    if args.time_accuracy is not None:
        s.time_accuracy_s = _number(args.time_accuracy, "--time-accuracy", 0, 10)
    return s.resolved()


# --- checks -------------------------------------------------------------------------------------

def precision(value, what: str) -> int | None:
    if isinstance(value, str) and value.strip().lower() == "none":
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    return _integer(value, what, 0, 6, hint="0 to 6, or \"none\"")


def systems(value, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(g, str) for g in value):
        raise ConfigError(f"{what} must be a list of constellations")
    out = tuple(g.strip().lower() for g in value)
    bad = [g for g in out if g not in SYSTEMS]
    if bad:
        raise ConfigError(f"{what}: unknown {', '.join(bad)} (known: {', '.join(SYSTEMS)})")
    return out


def _choice(value, allowed, what):
    if value not in allowed:
        raise ConfigError(f"{what} must be one of {', '.join(repr(a) for a in allowed)}")
    return value


def _text(value, what):
    if not isinstance(value, str):
        raise ConfigError(f"{what} must be a string")
    return value.strip()


def _address(value, what):
    value = _text(value, what)
    host, _, port = value.rpartition(":") if ":" in value else (value, "", "2947")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ConfigError(f"{what} must be host:port, like {DEFAULT_GPSD}")
    return f"{host}:{port}"


def _integer(value, what, low, high, hint=None):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{what} must be {hint or f'a whole number from {low} to {high}'}")
    return value


def _number(value, what, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not low <= value <= high:
        raise ConfigError(f"{what} must be a number from {low} to {high}")
    return float(value)

