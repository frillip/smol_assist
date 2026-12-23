"""The state file: the fetcher's record of what it holds, read by the web service.

One JSON file in the data directory, replaced whole and atomically (write a
temporary file, fsync, rename), so a reader sees the old state or the new one,
never half of each. Only the fetcher writes it, and the timer runs one fetcher
at a time (plus a lock, in ``acquire``).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from threading import Lock
from typing import Any


STATE_FILE = "state.json"
STATE_VERSION = 1


def empty_state() -> dict[str, Any]:
    return {"datasets": {}, "fetcher": {}, "version": STATE_VERSION}


def read_state(data_dir: Path) -> dict[str, Any]:
    """The fetcher's view: a missing file is a first run; a bad one is an error."""
    path = data_dir / STATE_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_state()
    state = json.loads(text)
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        raise ValueError(f"{path}: not a version {STATE_VERSION} state file")
    state.setdefault("datasets", {})
    state.setdefault("fetcher", {})
    return state


def write_state(data_dir: Path, state: dict[str, Any]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".state-", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(state, out, indent=1, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp_name, 0o640)
        os.replace(tmp_name, data_dir / STATE_FILE)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


class StateReader:
    """The web service's view: re-read only when the file changes.

    Returns None when the file is missing or unreadable, so /ready can say so
    instead of failing the request.
    """

    def __init__(self, data_dir: Path):
        self.path = data_dir / STATE_FILE
        self._signature: tuple[int, int, int] | None = None
        self._state: dict[str, Any] | None = None
        self._lock = Lock()

    def get(self) -> dict[str, Any] | None:
        with self._lock:
            try:
                st = self.path.stat()
                signature = (st.st_ino, st.st_mtime_ns, st.st_size)
                if signature != self._signature:
                    state = json.loads(self.path.read_text(encoding="utf-8"))
                    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
                        raise ValueError("unexpected state file version")
                    self._state, self._signature = state, signature
            except (OSError, ValueError):
                self._state, self._signature = None, None
            return self._state
