"""This host's time, and how far to trust it, for MGA-INI-TIME_UTC.

Ephemerides may be written only while our UTC is trusted, within the bound we
send (API: client obligations). The bound comes from chrony: the worst case
is |offset| + root delay / 2 + root dispersion, the same bound chronyc shows.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field

# How far our clock may move against the monotonic one between the check and the
# time sent, beyond the bound itself: chrony slewing normally, not a step.
STEP_ALLOWANCE_S = 0.05


@dataclass
class HostTime:
    synchronised: bool
    accuracy_s: float           # bound on our clock's error
    source: str                 # what said so
    # Both clocks when it was checked, to see a step between the check and its use.
    checked_real: float = field(default_factory=lambda: time.time())
    checked_mono: float = field(default_factory=lambda: time.monotonic())

    def stepped(self) -> float:
        """How far our clock has moved against the monotonic one since the check: more
        than accuracy_s + STEP_ALLOWANCE_S, and the bound no longer holds (TRUST)."""
        return (time.time() - self.checked_real) - (time.monotonic() - self.checked_mono)


def from_chrony(chronyc: str = "chronyc", timeout: float = 5.0) -> HostTime:
    """chronyc -c tracking: CSV of reference ID, name, stratum, ref time, system time
    offset, last offset, RMS offset, frequency, residual frequency, skew, root delay,
    root dispersion, update interval, leap status."""
    try:
        out = subprocess.run([chronyc, "-c", "tracking"], capture_output=True, text=True,
                             timeout=timeout, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return HostTime(False, float("inf"), f"chronyc failed: {exc}")
    return parse_tracking(out)


def parse_tracking(line: str) -> HostTime:
    f = line.split(",")
    if len(f) < 14:
        return HostTime(False, float("inf"), "chronyc: unexpected output")
    leap = f[13].strip()
    try:
        offset, root_delay, root_dispersion = float(f[4]), float(f[10]), float(f[11])
    except ValueError:
        return HostTime(False, float("inf"), "chronyc: unexpected output")
    stratum = int(f[2]) if f[2].isdigit() else 0
    synced = leap != "Not synchronised" and 0 < stratum < 16
    bound = abs(offset) + root_delay / 2 + root_dispersion
    return HostTime(synced, bound, f"chrony, {f[1] or f[0]}, stratum {stratum}, leap {leap}")
