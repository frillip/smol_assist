# Changelog

## 1.1.0 (2026-12-23)

Client:
- **Watcher** (`smol-assist-client-watch.service`, `python3 -m smol_assist_client.watch`):
  runs all the time and assists the receiver within seconds of it losing its
  fix: gpsd's TPV reports in gpsd mode, NAV-STATUS every 2 s on the device it
  holds in serial mode. It checks 2 s after the fix goes, then every minute
  while there is none. It stops the timer (`Conflicts=`): enable one or the
  other.
- **Timer every minute** (was 15 minutes), for those who prefer no resident
  process.
- **Fetches limited by state** (`--state`, the units' `StateDirectory`; times
  only): once per receiver start-up, again when the set is due (`expires`, at
  least 5 minutes on), 5 minutes after a failure or the service's
  `Retry-After`.
- **Quieter journal:** `LogLevelMax=notice`, so checks that find a fix or
  fetch nothing log nothing; tracebacks kept (`SyslogLevel=err`).
- The units no longer use `Restart=` for the oneshot client: the next run is
  the retry.

Measured on a ZED-F9T through gpsd: a cold boot to the fix reported in at
most 11 s (fix probably about 7 s), against about 30 s unaided.

Both: version strings set (they read 0.1.0-dev in 1.0.0); README rewritten.

Upgrading from 1.0.0: the configuration is unchanged. Copy
`client/smol_assist_client/` to `/opt/smol-assist/client/` (new: `state.py`,
`watch.py`) and the units in `client/deploy/` to `/etc/systemd/system/`, run
`sudo systemctl daemon-reload`, then enable one: the watcher
(`sudo systemctl disable --now smol-assist-client.timer`, then
`sudo systemctl enable --now smol-assist-client-watch.service`), or the timer
(`sudo systemctl restart smol-assist-client.timer`).

## 1.0.0 (2026-12-23)

First public release: the service (NTRIP and CDDIS RINEX sources, majority
store, `/assist` with `content=fields` and `ubx`) and the reference Linux
client (gpsd or serial, configuration in `client.toml`, ACK-paced window).
