# smol-assist service

Python, Flask, Gunicorn, behind Apache or nginx (or, on one host, on its own).

- `smol_assist/acquire.py`: the fetcher. A systemd timer runs one pass every
  5 minutes; it fetches what is due from the NASA CDDIS archive, checks each
  file, and records what it holds in `state.json`.
- `smol_assist/ingest.py`: the ingest service (long-running). Owns the store:
  NTRIP streams (`rtcm.py`) and the fetcher's RINEX files (`rinex_nav.py`)
  in, checked and merged by `store.py`, written to `store.json`.
- `smol_assist/app.py`: the web service. Reads `state.json` and `store.json`;
  serves `/assist` (built by `assist.py`), `/health`, `/ready` and
  `/dataset` (`API.md`).
- `smol_assist/ubx_mga.py`: the UBX-MGA encoder (`content=ubx`, `format=ubx`),
  also imported by the reference Linux client.
- `smol_assist/fields.py`, `records.py`: the broadcast field tables and the
  validity windows. `orbit.py`: satellite positions. `gnsstime.py`: time scales.
- `smol_assist/datasets.py`: what is fetched, the paths, schedules, expiry
  and health rules, shared by both.
- `smol_assist/cddis.py`: archive access with an Earthdata Login token.
- `smol_assist/rinex.py`: light checks on RINEX navigation files.
- `smol_assist/capture.py`: records ephemeris frames from a mountpoint to a
  file, for checking `rtcm.py` against pyrtcm (`INSTALL.md` §3).
- `smol_assist/config.py`, `smol_assist/state.py`: the configuration file
  (shared by the fetcher, ingest and capture), and the state file.

Installation: `INSTALL.md`. Tests: `python -m pytest -q` in this folder
(`requirements-test.txt`; no network). With pyrtcm installed,
`tests/test_rtcm_pyrtcm.py` checks every RTCM layout, scale and decoded
frame against it; without it those tests skip.
