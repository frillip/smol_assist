# smol_assist

GNSS assistance data for Smol Clocks and for NTP servers with u-blox
receivers: ephemerides, almanacs, ionosphere and UTC parameters, built from
free public sources and served with a validity window on every item.

| Folder | What |
| --- | --- |
| `service/` | The service, for anyone to run (on a public host, or on the same host as its client): data acquisition (`smol_assist.acquire`) and the web API (`smol_assist.app`). See `service/README.md` |
| `client/` | The reference Linux client for u-blox receivers: `smol-assist-inject` (builds frames from the fields, writes them through gpsd or the device), `smol-assist-client-watch` (runs it within seconds of the receiver losing its fix) and `smol-assist-validate` (checks the service's `content=ubx` frames). See `client/README.md`; installing: `client/INSTALL.md` |

The Smol Clock's own client (a `content=ubx` format client) lives in
smol_clock, `esp_src/src/assist/`, with the PIC's side in SML 2.17; exporting
it here as a portable ESP32 library is a later task.
