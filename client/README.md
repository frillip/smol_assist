# SmolAssist reference Linux client

Assistance for u-blox receivers on Linux hosts, from a SmolAssist service
(`../service`: run your own, on another host or the same one): GNSS timing
servers and anything else with a receiver that can be cold.
Installation, configuration and the unit: [INSTALL.md](INSTALL.md).

Three tools, standard library only (Python 3.11+, or 3.9+ with tomli), using the
service's MGA encoder (`service/smol_assist/ubx_mga.py`):

- **`smol-assist-inject`** (`python3 -m smol_assist_client.inject`): a field
  client. If the receiver has no fix, it fetches
  `content=fields`, builds the MGA frames on this host, and writes them to
  the receiver, each answered by its MGA-ACK: time (MGA-INI-TIME_UTC, with
  chrony's bound) and position (MGA-INI-POS_LLH) first, then the parameter
  sets and ephemerides. Without synchronised time nothing is sent.
- **`smol-assist-client-watch`** (`python3 -m smol_assist_client.watch`):
  the same check, run within seconds of the receiver losing its fix. It
  watches gpsd's TPV reports (gpsd mode) or polls NAV-STATUS on the device
  it holds open (serial mode), and once the fix has been gone 2 s, runs
  `smol-assist-inject`'s check; while there is still no fix, again every
  minute. In place of the every-minute timer.
- **`smol-assist-validate`** (`python3 -m smol_assist_client.validate`): the
  `content=ubx` tester. Fetches `content=fields,ubx` and checks every frame
  the service made: framing, contents against the fields, byte for byte
  against the frame built here, and, with pyubx2 installed, against pyubx2's
  decoding. `--inject` then writes the service's frames to a receiver, as a
  Smol Clock would.

All three read `/etc/smol-assist/client.toml` ([deploy/client.toml.example](deploy/client.toml.example)
documents every key); command-line options override it for one run
(`--help`). `--no-config` ignores the file.

## How it reaches the receiver

- **gpsd** (default): through gpsd's socket, as ubxtool does: each frame out
  as a `?DEVICE` line with `hexdata`, the receiver's answers in through
  `?WATCH` with `raw=2`. gpsd keeps the device, so whatever else reads from
  gpsd carries on.
- **serial**: the device itself (USB CDC or a UART), opened exclusively
  (`TIOCEXCL`). Nothing else may hold it.

## Pacing

u-blox ask for MGA writes to be paced by MGA-ACK, as the receiver's input
buffer is small. The client writes up to `window` frames ahead of their
ACKs, matching each ACK to its frame by message ID and the first payload
bytes (type and svId); a frame unanswered after `ack_timeout_s` is written
once more. `--timing` prints how long the ACKs took.

Measured on a ZED-F9T (TIM 2.20) behind an Intel E810, through gpsd: one
frame at a time took 72 s for 65 frames, each ACK about a second; two in
flight took 6 s, ACKs a median 0.11 s, none written twice; four or eight
were no faster and needed a few frames written twice. The ACKs come back
promptly, but that path holds each one until the next write or about a
second. So gpsd mode defaults to a window of 2, serial mode to 1 (stop and
wait).

## Results

Cold starts on that ZED-F9T (indoor antenna, 10 per arm, receiver's own time
to first fix): no assistance, median 30.7 s; ephemerides with time, 4.8 s;
ephemerides, time and position, 3.4 s, with five to six times the satellites
in the first fix. On a NEO-M9N over USB: no assistance about 60 s or more,
full assistance about 7 to 11 s.

## What each side sees

- **The receiver:** CFG-NAVSPG-ACKAIDING set to 1 in RAM for the run and put
  back if it was 0; nothing written to BBR or flash. MGA-INI time and
  position, then the frames. `--force` writes even with a fix (for testing:
  the receiver keeps what it has if it is newer).
- **The service** (`[service] server`, required: https://, or plain http://
  to this host only, with `plain_http = true`; redirects are not followed):
  the request, with the position rounded to `[privacy]
  precision` decimals (1 by default, about 11 km), or no position. Nothing
  about the receiver. The precise position stays on this host.

## Exit status

0 done, or the receiver has a fix; 1 frames refused or unanswered, or the
time not taken (nothing else is then sent); 2 bad
arguments or configuration; 3 this host's time not trusted (nothing sent);
4 the service, gpsd or the receiver unreachable. The unit's handling of each
is in INSTALL.md.

## Watched, or every minute

A receiver reset at any time, not only at boot, wants assistance at once: an
unaided ZED-F9T fixes in about 30 s, so help that comes a minute later is
often too late. The watcher (`smol-assist-client-watch.service`) checks 2 s
after the fix goes; the timer (`smol-assist-client.timer`) every minute.
Both run the same check. Measured on a ZED-F9T through gpsd, with an
earlier 5 s hold: the fix back within 16 s of a cold boot (70 frames
accepted in 7.9 s; the fix likely came during them), against about 30 s
unaided.

With `--state FILE` the client
remembers its fetches (times only) and fetches for a receiver without a fix
when it started since it was last assisted (worked out from NAV-STATUS's time
since start-up), when its set is due again, or 5 minutes after a failed
fetch (`smol_assist_client/state.py`). A session counts as assisted only if
the receiver took an ephemeris; otherwise it is a failure, tried again in 5
minutes, or an hour if every refusal says the receiver does not take these
messages (MGA-ACK infoCode 2, 3 or 6).

The time (MGA-INI-TIME_UTC) is built as it is written, and again if it is
written again after a lost MGA-ACK, so the receiver is never given a stale
copy. If the receiver does not take it, nothing else is sent: ephemerides
without the time are refused. And if this host's clock moved by more than
its bound between the check with chrony and the time being sent (a step),
nothing is sent at all. So the service sees about one request
per receiver start-up, and none while the receiver has a fix. Without
`--state` (by hand) every run without a fix fetches.

There is no setting to choose between them: the choice is which unit is
enabled, and the watcher's unit stops the timer (`Conflicts=`). The timer
leaves nothing running and, in serial mode, holds the device only for its
check; the watcher costs one resident Python process (and, in serial mode,
the device all the time) and answers in seconds.

## Tests

`python3 -m pytest -q client/tests` from the repository root: a simulated
receiver, gpsd and service (`tests/sim.py`), including a slow, polled link
for the window; no network.
