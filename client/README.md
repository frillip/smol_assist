# smol-assist reference Linux client

Assistance for u-blox receivers on Linux hosts, from a smol-assist service
(`../service`: run your own, on another host or the same one): GNSS timing
servers and anything else with a receiver that can be cold.
Installation, configuration and the unit: [INSTALL.md](INSTALL.md).

Two tools, standard library only (Python 3.11+, or 3.9+ with tomli), using the
service's MGA encoder (`service/smol_assist/ubx_mga.py`):

- **`smol-assist-inject`** (`python3 -m smol_assist_client.inject`): a field
  client. If the receiver has no fix, it fetches
  `content=fields`, builds the MGA frames on this host, and writes them to
  the receiver, each answered by its MGA-ACK: time (MGA-INI-TIME_UTC, with
  chrony's bound) and position (MGA-INI-POS_LLH) first, then the parameter
  sets and ephemerides. Without synchronised time nothing is sent.
- **`smol-assist-validate`** (`python3 -m smol_assist_client.validate`): the
  `content=ubx` tester. Fetches `content=fields,ubx` and checks every frame
  the service made: framing, contents against the fields, byte for byte
  against the frame built here, and, with pyubx2 installed, against pyubx2's
  decoding. `--inject` then writes the service's frames to a receiver, as a
  Smol Clock would.

Both read `/etc/smol-assist/client.toml` ([deploy/client.toml.example](deploy/client.toml.example)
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

0 done, or the receiver has a fix; 1 frames refused or unanswered; 2 bad
arguments or configuration; 3 this host's time not trusted (nothing sent);
4 the service, gpsd or the receiver unreachable. The unit's handling of each
is in INSTALL.md.

## Tests

`python3 -m pytest -q client/tests` from the repository root: a simulated
receiver, gpsd and service (`tests/sim.py`), including a slow, polled link
for the window; no network.
