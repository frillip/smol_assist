"""What the last runs did, so that a timer every minute does not fetch every minute.

The unit runs the client every minute, so a receiver that is reset is assisted
within a minute or so. Most runs find a fix and stop there, having asked the
receiver two questions and nothing else. Without a fix, this decides whether to
fetch:

- **The receiver started since we last assisted it** (it was reset, power
  cycled, or this is the first run): yes, at once. That is the case the short
  timer is for.
- **Same start, already assisted:** not again until the set's `expires` (the
  service's "fetch again then"), and never sooner than RETRY_AFTER_ASSIST. A
  receiver that has the frames and still no fix (no sky, a bad antenna) gains
  nothing from the same set every minute.
- **Same start, the last fetch failed** (the service down, refusing, or over its
  rate limit): not before RETRY_AFTER_FAILURE, or the service's Retry-After if
  longer.

The receiver's start is worked out as our time less NAV-STATUS msss (time since
its start-up or reset). msss wraps after 49.7 days, which looks like a restart:
at most one extra fetch then, and only without a fix.

The file is written only when the client fetched (so not every minute: SD
cards), atomically, mode 0600. It holds times and nothing about the position.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path

RETRY_AFTER_ASSIST = 300    # s: the clock's gap between automatic fetches, too
RETRY_AFTER_FAILURE = 300   # s
RESTART_SLACK = 5.0         # s: our clock and msss read a moment apart, a USB or gpsd delay between


@dataclass
class State:
    receiver_start: float | None = None   # our time less msss, when we last fetched for it
    assisted: float | None = None         # when frames were last written
    expires: float | None = None          # that set's `expires`
    failed: float | None = None           # when the last fetch failed
    retry_after: float | None = None      # the service's Retry-After for that failure, s


def load(path: Path | None) -> State:
    """The saved state; empty (so: fetch) if there is none or it cannot be read."""
    if path is None:
        return State()
    try:
        raw = json.loads(Path(path).read_text())
        known = {f.name for f in fields(State)}
        return State(**{k: float(v) for k, v in raw.items() if k in known and v is not None})
    except (OSError, ValueError, TypeError):
        return State()


def save(path: Path | None, state: State) -> None:
    if path is None:
        return
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(state), f, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def decide(state: State, now: float, receiver_start: float) -> tuple[bool, str]:
    """(fetch now?, why) for a receiver with no fix."""
    if state.receiver_start is None or receiver_start > state.receiver_start + RESTART_SLACK:
        return True, "the receiver started since it was last assisted"
    if state.failed is not None and (state.assisted is None or state.failed > state.assisted):
        wait = max(RETRY_AFTER_FAILURE, state.retry_after or 0)
        if now < state.failed + wait:
            return False, f"the last fetch failed {now - state.failed:.0f} s ago; next try in {state.failed + wait - now:.0f} s"
        return True, "retrying after a failed fetch"
    if state.assisted is not None:
        again = max(state.assisted + RETRY_AFTER_ASSIST, state.expires or 0)
        if now < again:
            return False, (f"assisted {now - state.assisted:.0f} s ago and no fix yet; "
                           f"a new set in {again - now:.0f} s")
        return True, "the last set is due again"
    return True, "not assisted yet"


def after_assist(receiver_start: float, now: float, expires: float | None) -> State:
    return State(receiver_start=receiver_start, assisted=now, expires=expires)


def after_failure(state: State, receiver_start: float, now: float, retry_after: float | None) -> State:
    same = state.receiver_start is not None and abs(receiver_start - state.receiver_start) <= RESTART_SLACK
    return State(receiver_start=receiver_start,
                 assisted=state.assisted if same else None,
                 expires=state.expires if same else None,
                 failed=now, retry_after=retry_after)
