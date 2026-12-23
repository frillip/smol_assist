"""Configuration of the fetcher and the ingest service: one TOML file, with the secrets.

It holds the Earthdata token (fetcher) and the NTRIP credentials (ingest).
Both run as the smol-assist user. The web service is configured by
environment variables in its systemd unit, as tzinfo is, and never sees the file.
"""

from __future__ import annotations

import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import SOFTWARE_VERSION


DEFAULT_CONFIG_PATH = "/etc/smol-assist/smol-assist.toml"
DEFAULT_DATA_DIR = "/var/lib/smol-assist"
DEFAULT_BASE_URL = "https://cddis.nasa.gov/archive/gnss/data"
DEFAULT_USER_AGENT = f"smol-assist/{SOFTWARE_VERSION}"
DEFAULT_KEEP_DAYS = 3
DEFAULT_TIMEOUT_S = 30.0

# IGS long station name: 4-character site, monument digit, receiver digit,
# ISO 3166 country code, e.g. APO100USA.
STATION_RE = re.compile(r"[A-Z0-9]{4}[0-9]{2}[A-Z]{3}")

# Every key the file may hold. Anything else is a typo and refused, rather
# than silently ignored.
TOP_KEYS = {"data_dir", "keep_days", "cddis", "stations", "ntrip"}
CDDIS_KEYS = {"token", "base_url", "user_agent", "timeout_s"}
STATION_KEYS = {"hourly", "min_fresh"}
NTRIP_KEYS = {"host", "port", "username", "password", "mountpoints", "timeout_s"}
MOUNTPOINT_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
HOST_RE = re.compile(r"[A-Za-z0-9.-]{1,253}")


class ConfigError(Exception):
    """The configuration file is missing, unsafe or malformed."""


@dataclass(frozen=True)
class Config:
    data_dir: Path
    keep_days: int
    token: str
    base_url: str
    user_agent: str
    timeout_s: float
    stations: tuple[str, ...]
    min_fresh: int
    ntrip: "NtripConfig | None" = None


@dataclass(frozen=True)
class NtripConfig:
    host: str
    port: int
    username: str
    password: str
    mountpoints: tuple[str, ...]
    timeout_s: float = 60.0


def _unknown(table: dict, allowed: set[str], where: str) -> None:
    extra = sorted(set(table) - allowed)
    if extra:
        raise ConfigError(f"unknown key(s) in {where}: {', '.join(extra)}")


def _table(doc: dict, name: str, allowed: set[str]) -> dict:
    table = doc.get(name, {})
    if not isinstance(table, dict):
        raise ConfigError(f"[{name}] must be a table")
    _unknown(table, allowed, f"[{name}]")
    return table


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> Config:
    """Read and check the configuration file."""
    path = Path(path)
    try:
        mode = path.stat().st_mode
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc

    # TRUST: the file holds a credential. Refuse it if anyone else can read it,
    # or anyone but its owner and group can change it.
    if mode & (stat.S_IROTH | stat.S_IWOTH | stat.S_IWGRP):
        raise ConfigError(f"{path} must not be world-readable or group/world-writable (chmod 0640)")

    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    _unknown(doc, TOP_KEYS, "the top level")
    cddis = _table(doc, "cddis", CDDIS_KEYS)
    stations = _table(doc, "stations", STATION_KEYS)

    token = cddis.get("token")
    if not isinstance(token, str) or not token.strip():
        raise ConfigError("[cddis] token is required (an Earthdata Login user token)")

    base_url = cddis.get("base_url", DEFAULT_BASE_URL)
    parts = urlsplit(base_url) if isinstance(base_url, str) else None
    # TRUST: the token is sent to this host, so only over HTTPS.
    if parts is None or parts.scheme != "https" or not parts.hostname:
        raise ConfigError("[cddis] base_url must be an https:// URL")

    user_agent = cddis.get("user_agent", DEFAULT_USER_AGENT)
    if not isinstance(user_agent, str) or not user_agent.strip():
        raise ConfigError("[cddis] user_agent must be a non-empty string")

    timeout_s = cddis.get("timeout_s", DEFAULT_TIMEOUT_S)
    if not isinstance(timeout_s, (int, float)) or not 1 <= timeout_s <= 300:
        raise ConfigError("[cddis] timeout_s must be between 1 and 300")

    hourly = stations.get("hourly", [])
    if not isinstance(hourly, list) or not all(isinstance(s, str) for s in hourly):
        raise ConfigError("[stations] hourly must be a list of station names")
    hourly = [s.strip().upper() for s in hourly]
    bad = [s for s in hourly if not STATION_RE.fullmatch(s)]
    if bad:
        raise ConfigError(f"[stations] hourly: not a long station name (like APO100USA): {', '.join(bad)}")
    if len(set(hourly)) != len(hourly):
        raise ConfigError("[stations] hourly lists a station twice")

    min_fresh = stations.get("min_fresh", 1 if hourly else 0)
    if not isinstance(min_fresh, int) or not 0 <= min_fresh <= len(hourly):
        raise ConfigError("[stations] min_fresh must be between 0 and the number of stations")

    keep_days = doc.get("keep_days", DEFAULT_KEEP_DAYS)
    if not isinstance(keep_days, int) or not 1 <= keep_days <= 60:
        raise ConfigError("keep_days must be between 1 and 60")

    data_dir = doc.get("data_dir", DEFAULT_DATA_DIR)
    if not isinstance(data_dir, str) or not Path(data_dir).is_absolute():
        raise ConfigError("data_dir must be an absolute path")

    return Config(
        ntrip=_ntrip(doc),
        data_dir=Path(data_dir),
        keep_days=keep_days,
        token=token.strip(),
        base_url=base_url.rstrip("/"),
        user_agent=user_agent.strip(),
        timeout_s=float(timeout_s),
        stations=tuple(hourly),
        min_fresh=min_fresh,
    )


def _ntrip(doc: dict) -> NtripConfig | None:
    """[ntrip]: optional. Without it the ingest service uses RINEX files only."""
    if "ntrip" not in doc:
        return None
    table = _table(doc, "ntrip", NTRIP_KEYS)
    host = table.get("host", "products.igs-ip.net")
    port = table.get("port", 443)
    user, password = table.get("username"), table.get("password")
    mounts = table.get("mountpoints", ["BCEP00BKG0"])
    timeout_s = table.get("timeout_s", 60)
    if not isinstance(host, str) or not HOST_RE.fullmatch(host):
        raise ConfigError("[ntrip] host must be a host name")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError("[ntrip] port must be a port number")
    if not (isinstance(user, str) and user and isinstance(password, str) and password):
        raise ConfigError("[ntrip] username and password are required")
    if (not isinstance(mounts, list) or not mounts
            or not all(isinstance(m, str) and MOUNTPOINT_RE.fullmatch(m) for m in mounts)):
        raise ConfigError("[ntrip] mountpoints must be a non-empty list of mountpoint names")
    if len(set(mounts)) != len(mounts):
        raise ConfigError("[ntrip] mountpoints lists one twice")
    if not isinstance(timeout_s, (int, float)) or not 10 <= timeout_s <= 600:
        raise ConfigError("[ntrip] timeout_s must be between 10 and 600")
    # TRUST: the credentials go over TLS only; NTRIP v2 over HTTPS (BKG serves it on 443).
    return NtripConfig(host, port, user, password, tuple(mounts), float(timeout_s))
