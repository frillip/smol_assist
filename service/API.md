# SmolAssist API, version 1

Base path: `/smol/assist/api/v1/` (until 1.1.0 `/smol_assist/api/v1/`, which
a deployment keeps answering for clients that store their path, such as the
Smol Clocks: the front end maps it onto the new one, `INSTALL.md` §6). GET only. Responses are JSON with keys in
alphabetical order. Times are Unix seconds, UTC. Errors, as tzinfo v1:
`{"error": {"code": "...", "message": "..."}}`.

## GET /assist

Ephemerides and parameters for a receiver, each with its validity window.

Two kinds of client: **field clients** take the broadcast
integers (`content=fields`) and build what their receiver needs; **format
clients** ask for exactly what they inject (`content=ubx`: u-blox MGA frames,
base64). `content=fields,ubx` gives both, for testing one against the other.
Almanacs (`include=alm`) return empty lists: not built yet.

### Parameters

| Parameter | Values | Default | Meaning |
| --- | --- | --- | --- |
| `gnss` | comma list of `gps`, `glo`, `gal`, `bds`, `qzss`, `navic`, `sbas` | all | Constellations wanted. `navic`, `sbas`: accepted, nothing served yet |
| `lat`, `lon` | decimal degrees, both or neither | none | Keep only satellites above the mask from here, now, in 30 min or in an hour |
| `prec` | 0–6 | from the decimals sent | As tzinfo v1: the rounding cell. The server rounds `lat`/`lon` to it |
| `mask` | −10 to 30 | −5 | Elevation mask, degrees; needs a position |
| `include` | comma list of `eph`, `alm`, `iono`, `utc` | `eph,iono,utc` | Parts wanted. Time offsets (Galileo GGTO, GLONASS) come with `utc` |
| `content` | comma list of `fields`, `ubx` | `fields` | What each record carries (below) |
| `format` | `json`, `ubx` | `json` | `ubx`: the MGA frames alone, concatenated, `application/octet-stream`: parameter frames first, then ephemerides. Implies `content=ubx` |

Only records valid now and for at least 15 more minutes are returned. Per
satellite, the newest such record.

### Response

```json
{
  "data": {"ephemeris": ["ntrip BCEP00BKG0", "rinex"], "parameters": ["gps iono: rinex", "gps utc: rinex"]},
  "expires": 1797738000,
  "generated": 1797724800,
  "gnss": {
    "gps": {
      "ephemeris": [{"af0": 222591, "...": "...", "confirmed": true, "received": 1797724713,
                     "source": "ntrip", "sv": 1, "valid_from": 1797717582, "valid_until": 1797731982}],
      "iono": {"alpha": [9, -2, -1, 2], "beta": [46, -8, -2, 13], "source": "rinex",
               "valid_from": 1797467982, "valid_until": 1797735582},
      "utc": {"a0": 3, "a1": 4, "dn": 7, "dt_ls": 18, "dt_lsf": 18, "source": "rinex", "tot": 36,
              "valid_from": 1797467982, "valid_until": 1797735582, "wn_lsf": 137, "wnt": 146}
    },
    "navic": {"ephemeris": []}
  },
  "location": {"lat": 51.18, "lon": -1.83, "radius_m": 657},
  "mask_deg": -5.0,
  "refresh_after": 1797730782,
  "version": 1
}
```

- **`content=ubx`:** each record is only `sv`, `valid_from`, `valid_until` and
  `ubx`, the whole MGA frame (sync to checksum) in base64; each parameter set
  only its window and `ubx`. Constellation and kind come from where it sits.
  A record with no frame is left out: GLONASS from RINEX alone (no FT or M),
  QZSS UTC and iono and Galileo iono (no MGA message), a UTC set without its
  leap announcement. BeiDou above svId 37 is included; M9 and F10 receivers
  take MGA-BDS-EPH only for 1–37, so their clients drop those. F10 has no
  MGA-GLO messages. Encoder: `smol_assist/ubx_mga.py`.
- **`content=fields,ubx`:** the fields with `ubx` added (`null` where no frame
  can be made).
- **Fields:** the raw broadcast integers at the ICD's scales; names as
  in the design's API document and `fields.py`. GLONASS values are signed
  integers (sign-magnitude as broadcast, decoded).
- **Leap announcement in `utc`** (`dt_lsf`, `wn_lsf`, `dn`): only as a source
  stated it. RINEX 2 files and many station RINEX 3 files give ΔtLS alone;
  the store then takes the newest complete announcement it holds (from a
  merged RINEX 3 file). With none, these three are `null`, never guessed.
- **`source`:** `ntrip` if any NTRIP stream delivered the record, else `rinex`.
  **`confirmed`:** two independent sources (a stream and RINEX, or two
  streams) delivered the same record and agreed on every compared field:
  coefficients exactly between streams and within 1 LSB against RINEX;
  reference times, issue counters, health and the fit flag exactly. A record
  from a single source is served (`confirmed` false) once it passes the
  plausibility checks, and a jump check against the satellite's previous
  record. A record whose sources disagree is not served, unless one version
  has more independent sources (at least two) than any other; the accuracy
  index served is the worst any agreeing source gave.
- **Margin:** every returned record (and parameter set) is valid for at least
  15 minutes after `generated` plus the 60 s a response may be cached.
- **`data`:** where the response came from: `ephemeris`, the sources behind
  the returned records; `parameters`, one entry per returned parameter set
  (`"<gnss> <kind>: <source>"`, the source being `rinex` or an NTRIP
  mountpoint).
- **Windows:** GPS toe ± half the fit interval; QZSS toe ± 1 h;
  Galileo toe to toe + 4 h (E14, E18: + 2 h); BeiDou toe − 1 h to toe + 3 h,
  geostationary satellites included; GLONASS tb ± 30 min.
- **`expires`:** with ephemerides, the last time (in 5 min steps, at most
  1 h ahead, the visibility filter's horizon) at which some requested
  constellation still has four returned satellites that are healthy, inside
  their windows and, with a position, at least 5° up whatever the mask;
  `generated` if none has four now. Without ephemerides, the earliest
  `valid_until` of the returned parameter sets. It says when to fetch again,
  not when to throw the set away: a thin set (`expires` at `generated`) still
  carries records worth writing once, each inside its own window. A client
  fetches again after `expires`, but not more often than every 5 minutes, so
  a clock that never finds a fix stays inside the rate limit with room for
  others behind the same address.
- **`refresh_after`:** the earliest window end among the returned records and
  parameter sets, less 10 min, kept between 15 min and 2 h after `generated`.
- A constellation asked for is always present; with nothing valid its lists
  are empty.

### Errors

| Status | Code | When |
| --- | --- | --- |
| 400 | `invalid_gnss`, `invalid_include`, `invalid_format`, `invalid_content` | Unknown value |
| 400 | `incomplete_coordinates`, `invalid_coordinates`, `invalid_lat`, `invalid_lon`, `invalid_prec`, `invalid_mask`, `prec_without_position` | Position parameters |
| 429 | `rate_limited` | Over 12 requests an hour per address (IPv6: per /64), bursts of 4; `Retry-After` set |
| 503 | `not_ready` | No valid ephemeris for any requested constellation, or no store yet |

Identical requests within 60 s are answered from a cached response (and
still count against the limit).

### Clients

- **Smol Clock** (smol_clock `esp_src/src/assist/`, ESP 0.6.6, SML 2.17): a
  format client. `content=ubx&gnss=gps,gal,bds,qzss,glo` (no `glo` on an
  F10), with `lat`/`lon` at one decimal and `prec=1`, or no position at all.
  It reads the body as it arrives with a small push JSON reader and keeps
  each frame in its own allocation; it drops BeiDou above svId 37 and, on an
  F10, GLONASS. Any status other than 200 counts as a failure: the next
  automatic fetch an hour later (so `Retry-After` is never shorter than its
  wait). Its user agent is `SMOL CLOCK V2/<version>`.
- **Reference Linux client** (`client/`): a field client (`content=fields`)
  that builds its own frames; its validator asks `content=fields,ubx`.

### Compatibility

Version 1 changes only by adding: new keys, new constellations, new kinds.
What existing clients depend on, and what must not change without a version
2:

- `version` 1, `generated` and `expires` at the top; errors as
  `{"error": {"code": ...}}`.
- Records under `gnss.<constellation>.ephemeris[]` and parameter sets at
  `gnss.<constellation>.<utc|time_offset|iono>`, each one JSON object holding
  `valid_from`, `valid_until`, `ubx` and, for an ephemeris, `sv`. Key order
  carries no meaning, and no client reads it.
- The C reader's limits (the library in `src/`, which the clocks run): keys up to 23
  characters, nesting up to 8 levels, strings up to 159 characters (base64
  of the longest MGA frame is 128). Past them it carries on without what is
  there: a longer key matches nothing (what is under it is not read), a
  deeper container is skipped whole, a longer string is ignored. So a record
  must keep its keys, depth and frame within the limits; anything new may
  exceed them only where no client needs it. Clocks built before 2026-12-24
  (smol_clock before `a93aef3`) fail the whole response on a longer key or
  deeper nesting.
- The reader keeps at most 160 records of one response (those its receiver
  cannot take are not counted): about 125 for an M9 without a position
  today (estimated).
- Checked on every change: `service/tests/test_library.py` renders
  responses with this service and reads them with the library built on the
  host (the contract test).

### Privacy

A request carries the client's position, rounded by the client, and its
address. Neither is kept: the service logs no query strings (the Gunicorn
access log format in `deploy/systemd/smol-assist.service` leaves them out)
and holds addresses only in memory, for the rate limit. The front end's own
access log is the operator's: see `INSTALL.md`.

## GET /health

The process answers. Always `200 {"status": "ok"}`.

## GET /ready

`200` with `"status": "ready"`, or `503` with `"status": "not_ready"`. Each
check is reported:

| Check | True when | Gates readiness |
| --- | --- | --- |
| `store` | The ingest service wrote its snapshot in the last 3 minutes | yes |
| `ephemerides` | At least one constellation has 4 or more servable satellites | yes |
| `ntrip` | At least one NTRIP stream is connected | no |
| `fetcher` | The fetcher ran in the last 15 minutes | no |
| `rinex_files` | The station or merged GPS RINEX files are fresh | no |
| `utc_parameters` | GPS UTC parameters are available | no |
| `auth` | CDDIS accepted the token on the last run, and it does not expire within 14 days | no |

## GET /dataset

What the service holds. `503 no_data` until the fetcher or the ingest
service has run once.

| Key | Meaning |
| --- | --- |
| `datasets` | The RINEX files the fetcher keeps (below) |
| `fetcher` | `last_run`, `last_run_ok` (false if CDDIS refused the token), `software` |
| `store` | The ingest service's view (below) |
| `generated`, `software`, `version` | This response; the web service's version; API version 1 |

`store`:

| Key | Meaning |
| --- | --- |
| `gnss` | Per constellation: `records` held, `servable` now, `confirmed` among those, `disputed`, `jump`, `newest_ref` |
| `agreement` | Per pair of source classes (e.g. `ntrip:BCEP00BKG0\|rinex`): deliveries that agreed `exact`ly, `within_1lsb` (against RINEX only), or `disputed` (a different version of the record; it may then be outvoted rather than withheld) |
| `events` | The last 10 disputes, jumps and refused records |
| `ntrip` | Per mountpoint: `connected`, `connected_since`, `last_frame`, `frames`, `bytes`, `crc_errors`, `messages` (per RTCM type), `records` (per outcome), `reconnects`, `last_error` |
| `rinex` | `files` read, `last_file`, `last_scan`, `last_error` |
| `leap_seconds`, `generated`, `software` | |

Each RINEX dataset (`station_hourly`, `gps_hourly_merged`, `multi_gnss_daily`):

| Key | Meaning |
| --- | --- |
| `title`, `gives`, `source`, `doi` | What it is, what it is used for, where from, the DOI to cite |
| `health` | `ok`; `degraded` (usable, but the last attempt failed, or not every configured station is fresh); `stale` (past `expires`); `missing` |
| `expires` | When it stops being usable unless refreshed; for `station_hourly`, when fewer than `min_fresh` stations would remain fresh |
| `files` | The newest file held (one per station for `station_hourly`): `file`, `url`, `sha256`, `bytes`, `last_modified`, `acquired`, `changed`, `checked`, `covers`, `expires`, `summary` (records and newest epoch per system) |
| `last_attempt`, `last_success`, `last_error` | |
| `stations` | `station_hourly` only: `configured`, `fresh`, `min_fresh` |

The data comes from NASA CDDIS and the BKG NTRIP casters (International GNSS
Service data); cite each RINEX dataset by its DOI.
