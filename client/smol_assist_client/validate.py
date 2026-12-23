#!/usr/bin/env python3
"""smol-assist-validate: checks the service's content=ubx frames, for the clocks' sake.

    python -m smol_assist_client.validate [--config FILE] [--lat 51.2 --lon -1.8] [--inject ...]

The clocks take the server's frames as they come (content=ubx); a field
client such as smol-assist-inject builds its own from the fields. This tool fetches content=fields,ubx and, for
every record and parameter set, checks the server's frame:

 1. framing: sync, class 0x13, the message ID for its constellation, the
    payload length for its message, the checksum;
 2. its contents decoded with our decoder against the JSON fields, field by
    field (catches the server's selection, base64 and JSON plumbing);
 3. byte for byte against the frame this host builds from the fields (the
    same encoder module, so this catches version skew between client and
    server, not encoder mistakes);
 4. with pyubx2 installed, decoded by pyubx2 (an independent decoder) and
    compared field by field through u-blox's own field names and scales.

With --inject it then writes the server's frames (not locally built ones) to
a receiver, as a clock would, through gpsd or serial, and reports the
receiver's MGA-ACKs: the clocks' path tested on a Linux host.

Exit status 0 all checks pass (and, with --inject, every frame accepted),
1 a check failed or the receiver refused frames, 4 unreachable.
"""

from __future__ import annotations

import argparse
import base64
import sys
import time

from smol_assist import ubx_mga

from . import config, fetch, frames, timesrc
from .inject import inject, log, open_transport
from .receiver import Receiver, ReceiverError
from .transport import TransportError

MESSAGE = {("gps", "ephemeris"): "MGA-GPS-EPH", ("qzss", "ephemeris"): "MGA-QZSS-EPH",
           ("gal", "ephemeris"): "MGA-GAL-EPH", ("bds", "ephemeris"): "MGA-BDS-EPH",
           ("glo", "ephemeris"): "MGA-GLO-EPH", ("gps", "iono"): "MGA-GPS-IONO", ("gps", "utc"): "MGA-GPS-UTC",
           ("gal", "utc"): "MGA-GAL-UTC", ("gal", "time_offset"): "MGA-GAL-TIMEOFFSET",
           ("bds", "iono"): "MGA-BDS-IONO", ("bds", "utc"): "MGA-BDS-UTC",
           ("glo", "time_offset"): "MGA-GLO-TIMEOFFSET"}

# u-blox's names and scales for each field (M9 SPG 4.04 interface description, extracted
# by machine 2026-12-21), for comparing with pyubx2, which follows u-blox's names.
UBLOX_NAMES = {
    "MGA-GPS-EPH": {
        "sv": ("svId", '-'), "fit_interval": ("fitInterval", '-'), "ura": ("uraIndex", '-'),
        "health": ("svHealth", '-'), "tgd": ("tgd", '2^-31'), "iodc": ("iodc", '-'), "toc": ("toc", '2^4'),
        "af2": ("af2", '2^-55'), "af1": ("af1", '2^-43'), "af0": ("af0", '2^-31'), "crs": ("crs", '2^-5'),
        "delta_n": ("deltaN", '2^-43'), "m0": ("m0", '2^-31'), "cuc": ("cuc", '2^-29'),
        "cus": ("cus", '2^-29'), "e": ("e", '2^-33'), "sqrt_a": ("sqrtA", '2^-19'), "toe": ("toe", '2^4'),
        "cic": ("cic", '2^-29'), "omega0": ("omega0", '2^-31'), "cis": ("cis", '2^-29'),
        "crc": ("crc", '2^-5'), "i0": ("i0", '2^-31'), "omega": ("omega", '2^-31'),
        "omega_dot": ("omegaDot", '2^-43'), "idot": ("idot", '2^-43'),
    },
    "MGA-QZSS-EPH": {
        "sv": ("svId", '-'), "fit_interval": ("fitInterval", '-'), "ura": ("uraIndex", '-'),
        "health": ("svHealth", '-'), "tgd": ("tgd", '2^-31'), "iodc": ("iodc", '-'), "toc": ("toc", '2^4'),
        "af2": ("af2", '2^-55'), "af1": ("af1", '2^-43'), "af0": ("af0", '2^-31'), "crs": ("crs", '2^-5'),
        "delta_n": ("deltaN", '2^-43'), "m0": ("m0", '2^-31'), "cuc": ("cuc", '2^-29'),
        "cus": ("cus", '2^-29'), "e": ("e", '2^-33'), "sqrt_a": ("sqrtA", '2^-19'), "toe": ("toe", '2^4'),
        "cic": ("cic", '2^-29'), "omega0": ("omega0", '2^-31'), "cis": ("cis", '2^-29'),
        "crc": ("crc", '2^-5'), "i0": ("i0", '2^-31'), "omega": ("omega", '2^-31'),
        "omega_dot": ("omegaDot", '2^-43'), "idot": ("idot", '2^-43'),
    },
    "MGA-GAL-EPH": {
        "sv": ("svId", '-'), "iod_nav": ("iodNav", '-'), "delta_n": ("deltaN", '2^-43'),
        "m0": ("m0", '2^-31'), "e": ("e", '2^-33'), "sqrt_a": ("sqrtA", '2^-19'),
        "omega0": ("omega0", '2^-31'), "i0": ("i0", '2^-31'), "omega": ("omega", '2^-31'),
        "omega_dot": ("omegaDot", '2^-43'), "idot": ("iDot", '2^-43'), "cuc": ("cuc", '2^-29'),
        "cus": ("cus", '2^-29'), "crc": ("crc", '2^-5'), "crs": ("crs", '2^-5'), "cic": ("cic", '2^-29'),
        "cis": ("cis", '2^-29'), "toe": ("toe", '60'), "af0": ("af0", '2^-34'), "af1": ("af1", '2^-46'),
        "af2": ("af2", '2^-59'), "sisa": ("sisaIndexE1", '-'), "toc": ("toc", '60'),
        "bgd_e1e5b": ("bgdE1E5b", '2^-32'), "e1b_hs": ("healthE1B", '-'), "e1b_dvs": ("dataValidityE1", '-'),
        "e5b_hs": ("healthE5b", '-'), "e5b_dvs": ("dataValidity", '-'),
    },
    "MGA-BDS-EPH": {
        "sv": ("svId", '-'), "sat_h1": ("SatH1", '-'), "aodc": ("IODC", '-'), "a2": ("a2", '2^-66'),
        "a1": ("a1", '2^-50'), "a0": ("a0", '2^-33'), "toc": ("toc", '2^3'), "tgd1": ("TGD1", '0.1'),
        "urai": ("URAI", '-'), "aode": ("IODE", '-'), "toe": ("toe", '2^3'), "sqrt_a": ("sqrtA", '2^-19'),
        "e": ("e", '2^-33'), "omega": ("omega", '2^-31'), "delta_n": ("Deltan", '2^-43'),
        "idot": ("IDOT", '2^-43'), "m0": ("M0", '2^-31'), "omega0": ("Omega0", '2^-31'),
        "omega_dot": ("OmegaDot", '2^-43'), "i0": ("i0", '2^-31'), "cuc": ("Cuc", '2^-31'),
        "cus": ("Cus", '2^-31'), "crc": ("Crc", '2^-6'), "crs": ("Crs", '2^-6'), "cic": ("Cic", '2^-31'),
        "cis": ("Cis", '2^-31'),
    },
    "MGA-GLO-EPH": {
        "sv": ("svId", '-'), "ft": ("FT", '-'), "B": ("B", '-'), "m": ("M", '-'), "freq_channel": ("H", '-'),
        "x": ("x", '2^-11'), "y": ("y", '2^-11'), "z": ("z", '2^-11'), "vx": ("dx", '2^-20'),
        "vy": ("dy", '2^-20'), "vz": ("dz", '2^-20'), "ax": ("ddx", '2^-30'), "ay": ("ddy", '2^-30'),
        "az": ("ddz", '2^-30'), "tb": ("tb", '15'), "gamma_n": ("gamma", '2^-40'), "en": ("E", '-'),
        "delta_tau_n": ("deltaTau", '2^-30'), "tau_n": ("tau", '2^-30'),
    },
    "MGA-GPS-IONO": {
        "alpha0": ("ionoAlpha0", '2^-30'), "alpha1": ("ionoAlpha1", '2^-27'),
        "alpha2": ("ionoAlpha2", '2^-24'), "alpha3": ("ionoAlpha3", '2^-24'), "beta0": ("ionoBeta0", '2^11'),
        "beta1": ("ionoBeta1", '2^14'), "beta2": ("ionoBeta2", '2^16'), "beta3": ("ionoBeta3", '2^16'),
    },
    "MGA-GPS-UTC": {
        "a0": ("utcA0", '2^-30'), "a1": ("utcA1", '2^-50'), "dt_ls": ("utcDtLS", '-'),
        "tot": ("utcTot", '2^12'), "wnt": ("utcWNt", '-'), "wn_lsf": ("utcWNlsf", '-'), "dn": ("utcDn", '-'),
        "dt_lsf": ("utcDtLSF", '-'),
    },
    "MGA-GAL-UTC": {
        "a0": ("a0", '2^-30'), "a1": ("a1", '2^-50'), "dt_ls": ("dtLS", '-'), "tot": ("tot", '3600'),
        "wnt": ("wnt", '-'), "wn_lsf": ("wnLSF", '-'), "dn": ("dN", '-'), "dt_lsf": ("dTLSF", '-'),
    },
    "MGA-GAL-TIMEOFFSET": {
        "a0g": ("a0G", '2^-35'), "a1g": ("a1G", '2^-51'), "t0g": ("t0G", '3600'), "wn0g": ("wn0G", '-'),
    },
    "MGA-BDS-IONO": {
        "alpha0": ("alpha0", '2^-30'), "alpha1": ("alpha1", '2^-27'), "alpha2": ("alpha2", '2^-24'),
        "alpha3": ("alpha3", '2^-24'), "beta0": ("beta0", '2^11'), "beta1": ("beta1", '2^14'),
        "beta2": ("beta2", '2^16'), "beta3": ("beta3", '2^16'),
    },
    "MGA-BDS-UTC": {
        "a0": ("a0UTC", '2^-30'), "a1": ("a1UTC", '2^-50'), "dt_ls": ("dtLS", '-'), "wn_rec": ("wnRec", '-'),
        "wn_lsf": ("wnLSF", '-'), "dn": ("dN", '-'), "dt_lsf": ("dtLSF", '-'),
    },
    "MGA-GLO-TIMEOFFSET": {
        "na": ("N", '-'), "tau_c27": ("tauC", '2^-27'), "tau_gps": ("tauGps", '2^-31'),
        "b1": ("B1", '2^-10'), "b2": ("B2", '2^-16'),
    },
}

def _scale(text: str) -> float:
    if text == "-":
        return 1.0
    if text.startswith("2^"):
        return 2.0 ** int(text[2:])
    return float(text)


def expected_fields(item: fetch.Item) -> dict[str, int]:
    """What the frame should hold, from the JSON fields, in the encoder's terms."""
    want = dict(item.fields)
    if item.kind == "iono":
        want.update({f"alpha{i}": v for i, v in enumerate(item.fields["alpha"])})
        want.update({f"beta{i}": v for i, v in enumerate(item.fields["beta"])})
    if item.gnss == "glo" and item.kind == "ephemeris" and want.get("bn") is not None:
        want["B"] = want["bn"] | (4 if want.get("ln") else 0)
    if item.gnss == "glo" and item.kind == "time_offset" and want.get("tau_c") is not None:
        v = want["tau_c"]
        want["tau_c27"] = (abs(v) + 8) >> 4 if v >= 0 else -((abs(v) + 8) >> 4)
        want.setdefault("b1", 0)
        want.setdefault("b2", 0)
    return want


def check_item(item: fetch.Item, pyubx2=None) -> list[str]:
    """Problems with the server's frame for this item ([] if none)."""
    what = frames.describe(item)
    if item.ubx is None:
        return []                                   # no frame offered (no MGA message, etc.)
    try:
        frame = base64.b64decode(item.ubx, validate=True)
    except ValueError:
        return [f"{what}: ubx is not base64"]
    found = list(ubx_mga.frames_in(frame))
    if len(found) != 1 or len(frame) != 8 + len(found[0][2]):
        return [f"{what}: not exactly one valid UBX frame (sync, length or checksum)"]
    cls, msg_id, payload = found[0]
    if cls != ubx_mga.CLASS_MGA or msg_id != ubx_mga.MSG_ID[item.gnss]:
        return [f"{what}: class/ID 0x{cls:02x} 0x{msg_id:02x}, expected 0x13 0x{ubx_mga.MSG_ID[item.gnss]:02x}"]
    problems = []
    try:
        system, kind, got = ubx_mga.decode(frame)
    except (ValueError, KeyError) as exc:
        return [f"{what}: {exc}"]
    if (system, kind) != (item.gnss, item.kind):
        problems.append(f"{what}: the frame is {system} {kind}")
    want = expected_fields(item)
    for name, value in got.items():
        if name in want and want[name] != value:
            problems.append(f"{what}: {name} is {value} in the frame, {want[name]} in the fields")
    try:
        local = (ubx_mga.ephemeris(item.gnss, item.sv, item.fields) if item.kind == "ephemeris"
                 else ubx_mga.parameters(item.gnss, item.kind, item.fields))
    except ubx_mga.EncodeError as exc:
        local = None
        problems.append(f"{what}: the server sent a frame this host cannot build ({exc})")
    if local is not None and local != frame:
        problems.append(f"{what}: differs from the locally built frame")
    if pyubx2 is not None:
        problems += check_with_pyubx2(pyubx2, item, frame, got, what)
    return problems


def check_with_pyubx2(pyubx2, item, frame: bytes, got: dict[str, int], what: str) -> list[str]:
    name = MESSAGE[(item.gnss, item.kind)]
    try:
        msg = pyubx2.UBXReader.parse(frame)
    except Exception as exc:                        # noqa: BLE001: report whatever pyubx2 raises
        return [f"{what}: pyubx2 cannot parse it ({exc})"]
    problems = []
    if getattr(msg, "identity", None) != name:
        problems.append(f"{what}: pyubx2 calls it {getattr(msg, 'identity', '?')}, expected {name}")
    unmapped = []
    for ours, (theirs, scale_text) in UBLOX_NAMES[name].items():
        value = getattr(msg, theirs, None)
        if value is None or ours not in got:
            unmapped.append(theirs)
            continue
        raw, scale = got[ours], _scale(scale_text)
        if value == raw or abs(value - raw * scale) <= max(abs(raw * scale) * 1e-9, 1e-15):
            continue
        problems.append(f"{what}: pyubx2 reads {theirs} = {value}, the frame holds {raw} (x {scale_text})")
    if unmapped:
        log(f"  {what}: pyubx2 has no attribute for {', '.join(unmapped)} (not compared)")
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="smol-assist-validate", description=__doc__.splitlines()[1],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    config.add_arguments(p)
    p.add_argument("--no-pyubx2", action="store_true", help="skip the pyubx2 check even if it is installed")
    p.add_argument("--inject", action="store_true", help="then write the server's frames to a receiver")
    args = p.parse_args(argv)
    try:
        s = config.from_arguments(args)
    except config.ConfigError as exc:
        log(f"configuration: {exc}")
        return 2

    pyubx2 = None
    if not args.no_pyubx2:
        try:
            import pyubx2  # type: ignore
        except ImportError:
            log("pyubx2 not installed: the independent decoder check is skipped")
    try:
        lat, lon = (s.latitude, s.longitude) if s.precision is not None else (None, None)
        req = fetch.Request(s.server, s.gnss, lat, lon, s.precision, ("fields", "ubx"), plain_http=s.plain_http)
        answer = fetch.fetch(req)
    except fetch.FetchError as exc:
        log(f"service: {exc}")
        return 4
    now = time.time()
    all_items = fetch.items(answer)
    problems: list[str] = []
    checked = 0
    for item in all_items:
        found = check_item(item, pyubx2)
        checked += item.ubx is not None
        problems += found
    for line in problems:
        log("FAIL", line)
    log(f"checked {checked} frames ({sum(1 for i in all_items if i.ubx is None)} items had none): "
        f"{len(problems)} problems" + ("" if pyubx2 else "; pyubx2 not used"))
    if problems or not args.inject:
        return 1 if problems else 0

    try:
        fetch.check_generated(answer, now)
    except fetch.FetchError as exc:
        log(str(exc))
        return 1
    transport = None
    try:
        transport = open_transport(s)
        rx = Receiver(transport, log)
        identity = rx.identity()
        log(f"receiver: {identity.module} {identity.firmware} protocol {identity.protocol}")
        host = (timesrc.HostTime(True, s.time_accuracy_s, "as configured") if s.time_accuracy_s is not None
                else timesrc.from_chrony())
        if not host.synchronised:
            log(f"host time not trusted ({host.source}): not injecting")
            return 3
        usable = [i for i in all_items if i.ubx and fetch.usable(i, time.time())
                  and identity.takes(i.gnss, i.sv, i.kind)]
        usable.sort(key=frames.sort_key)
        server_frames = [(frames.describe(i), base64.b64decode(i.ubx)) for i in usable]
        report = inject(rx, server_frames, host, frames.leap_seconds(all_items), s.position,
                        s.ack_timeout_s, s.window, s.transit_s)
        log(f"server frames: sent {report.sent}, accepted {report.accepted}, refused {len(report.refused)}, "
            f"unacknowledged {len(report.unacknowledged)}")
        for what, code, meaning in report.refused:
            log(f"  refused {what}: {meaning} ({code})")
        return 0 if not report.refused and not report.unacknowledged else 1
    except (TransportError, ReceiverError, OSError) as exc:
        log(f"receiver: {exc}")
        return 4
    finally:
        if transport is not None:
            transport.close()


if __name__ == "__main__":
    sys.exit(main())
