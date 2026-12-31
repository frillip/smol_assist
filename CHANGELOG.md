# Changelog

## Unreleased

- **The repository is also an Arduino library, `SmolAssist`.** `client_c/` is
  now `src/`, its tests are in `tests/`, and `SmolAssist.h` includes all of it.
  The code is unchanged. Its version is `SMOL_ASSIST_VERSION` in `SmolAssist.h`
  (was `ASSIST_CLIENT_C_VERSION`), the same as in `library.properties`. The
  entries below call it `client_c`. The service and the Linux client have not
  moved: nothing to do for an installation.

From the adversarial review (items 9 and 16):
- **client_c: a plan cut short by `max` is never parameters alone.**
  `assist_plan()` returned the parameter sets ahead of the first ephemeris
  when `max` left no room for one, because it counted eligible ephemerides,
  not those in the plan. It now returns 0 then. No caller passed less than
  the store's capacity, so nothing in the field was affected.
- **README and API.md:** a record from a single source is served
  (`confirmed` false) once it passes the plausibility and jump checks; the
  README had said a record is served only when its sources agree.

Service store:
- **Arrival order changes nothing.** Every distinct delivery of a record is
  kept, and its versions are worked out from all of them in a fixed order. A
  RINEX record within 1 LSB of two streams that disagree (2 LSB apart) used
  to join whichever came first, deciding which was served; it now votes for
  neither, and the streams stay disputed.
- **The window is always the served version's.** A version disputed and
  then confirmed could keep the other version's window: an ephemeris was
  served an hour past its fit interval.
- **A borrowed leap announcement lasts no longer than itself.** A UTC set
  without one takes the newest complete announcement only while it has the
  margin, and is served no longer than it lasts.
- **RINEX headers without `LEAP SECONDS`** use the store's current offset,
  not the compiled 18: after a future leap second, `dtLS` would have been a
  second wrong.
- **The rate limit's cost is bounded:** at most 10,000 addresses are
  remembered, and each request forgets up to two idle ones, where past 10,000
  each new address had looked through them all.
- **The rate limit goes by a monotonic clock.** With the host's clock set
  back an hour, every client seen before had to wait most of it.
- The store snapshot is version 3 (deliveries kept). Version 2 is read and
  written back as 3.

- **Watcher: dropouts stay out of the journal.** A fix gone for less than
  the 2 s hold (gpsd reports such moments for a receiver that keeps its fix)
  is logged at debug only; a loss is reported once it has lasted, as the
  check starts, and the fix coming back after that. gpsd's reports that
  queued up during a check are dropped, so the journal no longer shows the
  fix flickering in them after an injection.

Client:
- **MGA-INI-TIME_UTC is built at each write.** A copy written again after a
  lost MGA-ACK (1.5 s later) used to be the same bytes, so a stale time with
  the original accuracy.
- **Nothing after a time the receiver did not take** (refused for any
  reason, or no MGA-ACK). It used to stop only on infoCode 1, which a
  receiver does not send about the time itself, so never.
- **Assisted only if an ephemeris was taken.** A session with none taken was
  remembered as assisted, and the watcher or timer then left the receiver
  without a fix until the set was due (up to an hour). Now a failure: tried
  again in 5 minutes, or an hour if every refusal says the receiver does not
  take these messages (infoCode 2, 3 or 6).
- **A clock step stops the session.** If this host's clock moved by more
  than its bound between the chrony check and the time being sent, nothing
  is sent.

- **The path is now `/smol/assist/api/v1/`** (was `/smol_assist/api/v1/`),
  as SmolTzinfo's `/smol/tzinfo/api/v1/`: `/smol/` is the root for every
  service. The client asks the new path. The Apache and nginx examples map
  the old one onto the same service, for clients that store their path (the
  Smol Clocks); not a redirect, which they do not follow. Their access-log
  lines now match SmolTzinfo's (`smol_noquery`), so one copy serves both.
- **`client_c/`:** the portable C core of a `content=ubx` client (the
  streaming JSON reader, the frame store and the plan), moved here from the
  Smol Clock's ESP32 code. Its own receiver-family rules
  (`assist_family_rules`: an F9 now takes BeiDou above 37) and its own
  held-satellite set (`AssistHeld`), so nothing in it is clock-specific.
- **`client_c`'s JSON reader reports each array as it closes**
  (`ASSIST_JSON_ARRAY_END`, last in the enum): an empty array is no longer the
  same as a missing one. The store does not need it.
- **The contract test** (`service/tests/test_client_c.py`): responses
  rendered by the service read by `client_c` on every test run.
- API.md, *Compatibility*: the reader's limits as they now behave (past
  them it carries on), and the contract test.
- **CI** (`.github/workflows/ci.yml`), on every push and pull request: the
  service's tests on Python 3.11, 3.12 and 3.14 (the contract test among
  them), the Linux client's on 3.9 (with tomli), 3.11 and 3.14, and
  client_c's unit tests with gcc (sanitisers) and clang, plus a Cortex-M4
  compile with its size.

Upgrading: replace the front end's lines with the example's as you restart
the updated service (the old path then maps onto the new prefix, so both
answer); keep the old path's lines while any client uses it. On one host
with no front end, update the service and the client together.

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
