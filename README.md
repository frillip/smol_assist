# SmolAssist

GNSS assistance you host yourself, for u-blox receivers. The service collects
broadcast ephemerides from IGS real-time streams and CDDIS RINEX files,
cross-checks them, and serves them as raw broadcast fields or as ready-made
UBX-MGA frames, each with the window it is valid for. The reference Linux
client gives a receiver what it needs as soon as it loses its fix, through
gpsd or the serial device. A cold receiver then tracks satellites from data
it was given, instead of waiting to decode each ephemeris from the sky.

Written for Smol Clocks and for NTP servers with u-blox receivers; anyone can
run the service, on a public host or on the same host as its client.

## Results

Cold starts, 10 per arm:

| Receiver | How | Unaided | With assistance |
| --- | --- | --- | --- |
| ZED-F9T (TIM 2.20) | Through gpsd, the receiver's own TTFF | 30.7 s | **3.4 s**, with about 20 satellites in the first fix instead of 3–4 |
| NEO-M9N | Over USB, wall time to fix (two runs) | 114 s and 59.5 s | **6.7 s and 11 s** |

With the client's watcher on the ZED-F9T, a fix was reported at most 11 s
after a cold boot, with the receiver probably fixed about 7 s in.

## What is here

| Folder | What |
| --- | --- |
| `service/` | The service: data acquisition (`smol_assist.acquire`), the ingest daemon and store (`smol_assist.ingest`), and the web API (`smol_assist.app`). API: `service/API.md`; installing: `service/INSTALL.md` |
| `client/` | The reference Linux client: `smol-assist-inject` (builds frames from the fields, writes them through gpsd or the device), `smol-assist-client-watch` (runs it within seconds of the receiver losing its fix) and `smol-assist-validate` (checks the service's `content=ubx` frames). See `client/README.md`; installing: `client/INSTALL.md` |
| `src/` | The client library for microcontrollers, in portable C: a `content=ubx` client's streaming JSON reader, frame store and plan, as the Smol Clocks run it. With `library.properties`, this repository is an Arduino library as it stands: only `src/` is compiled. See `src/README.md` |
| `tests/` | The library's tests, run on the host. The service's tests also check it against the service's own responses |
| `CHANGELOG.md` | What changed in each release |

## Service

- **Sources:** broadcast ephemerides over NTRIP from the IGS real-time
  service, from two independently merged streams; CDDIS RINEX files, hourly
  and daily, for ionosphere and UTC parameters and as a second path.
- **A majority store:** every source's copy of a record is compared with
  the others. A record from one source is served once it passes the
  plausibility checks (`confirmed` false); a second, independent source that
  agrees confirms it. Where sources disagree, the version with more
  independent sources (at least two) than any other is served, and otherwise
  the record is withheld. A satellite whose new orbit jumps is held until an
  independent source confirms it. The outcome does not depend on the order
  the copies arrive in.
- **Validity windows:** each record carries the window it is valid for,
  measured on real data for each of GPS, Galileo, BeiDou, QZSS and GLONASS.
- **`/assist`:** `content=fields` (the broadcast integers), `content=ubx`
  (base64 MGA frames) or both, filtered by visibility when given a rounded
  position; `format=ubx` returns raw frames.
- **Open access,** rate-limited per address (12 requests an hour, a burst of
  4). The access log leaves out query strings, so client positions are not
  kept.
- **Deployment:** systemd units for the fetcher, the ingest daemon and
  Gunicorn, behind Apache or nginx; on one host, Gunicorn on `127.0.0.1`
  with no front end.
- **Needs:** a free NASA Earthdata token for CDDIS, and an NTRIP account with
  a caster carrying the merged streams (BKG's, for instance).

## Client

- **Watched or every minute.** The watcher
  (`smol-assist-client-watch.service`) runs all the time and assists the
  receiver within seconds of it losing its fix (a reset, a cold boot, a lost
  antenna): gpsd's TPV reports in gpsd mode, NAV-STATUS on the device it
  holds in serial mode. Or a timer every minute
  (`smol-assist-client.timer`), with no process left running. One or the
  other.
- **Fetch limits:** once per receiver start-up, again when the set is due, 5
  minutes after a failure (or the service's `Retry-After`). The only state
  kept is times.
- **Privacy:** one configuration file, `/etc/smol-assist/client.toml`, root's
  alone. `[privacy] precision` decides what leaves the host: 1 decimal
  (about 11 km) by default, or `"none"`. The precise position goes only to
  the receiver.
- **Connections:** https to any service, or plain http to a service on the
  same host only. Redirects are refused.
- **Pacing:** writes paced by MGA-ACK, with a window. A window of 2 cut a
  ZED-F9T injection through gpsd from 72 s to under 6 s.
- **Standard library only:** Python 3.11+, or 3.9+ with `tomli`.

## Limitations

- No almanacs yet: the `almanac` list in responses is always empty.
- NavIC and SBAS appear in the JSON only: u-blox has no MGA message for them.
- Tested on hardware with a ZED-F9T (through gpsd) and a NEO-M9N (over USB).
  The F10 family is supported by the encoder but not yet tested.

## Smol Clocks

The Smol Clock's own client (a `content=ubx` client on its ESP32, with the
PIC's side in SML 2.17) lives in smol_clock, `esp_src/src/assist/`, built on
the library in `src/`. The library does not fetch or write to the receiver by
itself yet: that part is planned.

## Acknowledgements

Broadcast ephemerides from the IGS real-time service, through BKG's NTRIP
casters, and from NASA's CDDIS (hourly mixed navigation files,
doi:10.5067/GNSS/gnss_hourly_x_001).
