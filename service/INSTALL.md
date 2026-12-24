# smol-assist service: installation

The model: Ubuntu or Debian, systemd, a Python virtual environment,
Gunicorn on a Unix socket behind Apache or nginx, which terminate HTTPS. The
examples use `assist.example.org` for the site. A service for one host only
(its client on the same machine) skips the front end: §7, *On one host*.
The parts:

- **Three units.** `smol-assist-fetch` (a oneshot run every 5 minutes by a
  timer) downloads RINEX files; `smol-assist-ingest` (long-running) owns the
  store: it reads those files, runs the NTRIP client, checks and merges
  everything, and writes `store.json`; `smol-assist` (Gunicorn) serves it.
  The fetcher and the ingest service hold the secrets; the web service never
  sees them.
- **Two accounts.** The fetcher and the ingest service run as the system
  user `smol-assist`, which alone can read the configuration file. The web
  service runs as `www-data`, as most web front ends expect, and reads the data directory
  through the `smol-assist` group. The application files are owned by root,
  so no service can change its own code.
- **One Gunicorn worker** (with threads): the per-address rate limit and the
  response cache live in the process.

Commands are run from this folder, `service/`, in a checkout of the repository.

## 1. Packages and account

```bash
sudo apt install python3-venv
sudo adduser --system --group --no-create-home --home /var/lib/smol-assist smol-assist
sudo install -d -o smol-assist -g smol-assist -m 0750 /var/lib/smol-assist
```

The data directory is where the fetcher and the ingest service write (raw
files, `state.json`, `store.json`). Their units also create it
(`StateDirectory=`, the same owner and mode), but the checks in §3 run
before any unit has started, so it is made here. Group `smol-assist` may read
it, others nothing; the web service gets the group through its unit
(`SupplementaryGroups=`), so `www-data` itself needs no change.

## 2. Application

```bash
sudo install -d -o root -g root -m 0755 /opt/smol-assist
sudo cp -a smol_assist wsgi.py requirements.txt /opt/smol-assist/
sudo python3 -m venv /opt/smol-assist/.venv
sudo /opt/smol-assist/.venv/bin/pip install -r /opt/smol-assist/requirements.txt
```

Optional, the host tests, run from the checkout with the same venv (no network needed):

```bash
sudo /opt/smol-assist/.venv/bin/pip install pytest
/opt/smol-assist/.venv/bin/python -m pytest -q
```

## 3. Configuration and secrets

Generate an Earthdata Login user token (https://urs.earthdata.nasa.gov/,
"Generate Token"), then:

```bash
sudo install -d -o root -g smol-assist -m 0750 /etc/smol-assist
sudo install -o root -g smol-assist -m 0640 deploy/smol-assist.toml.example /etc/smol-assist/smol-assist.toml
sudoedit /etc/smol-assist/smol-assist.toml        # token, stations, NTRIP username and password
```

Already installed with the earlier `fetch.toml`? Rename it and add the
`[ntrip]` section from the example:

```bash
sudo mv /etc/smol-assist/fetch.toml /etc/smol-assist/smol-assist.toml
```

The commands below find the package in the current directory, as the systemd
units do through `WorkingDirectory=`, so run them from `/opt/smol-assist`
(from a checkout, Python would use the checkout's copy instead). The
configuration is read from `/etc/smol-assist/smol-assist.toml` unless
`--config` says otherwise.

Check the token (prints its expiry, and lists one hour's files on the archive):

```bash
cd /opt/smol-assist
sudo -u smol-assist .venv/bin/python -m smol_assist.acquire check
```

Choose the stations: this lists every station with an hourly mixed
navigation file two hours ago (or for `YYYY-DDD-HH`); configured ones are
marked `*`. Pick a handful, well spread, and set `[stations] hourly`.

```bash
sudo -u smol-assist .venv/bin/python -m smol_assist.acquire stations
```

Check NTRIP: stream for 10 minutes, write nothing, and print the message
types, the satellites seen per system minute by minute, and how the stream
agrees with the RINEX records already in the store:

```bash
sudo -u smol-assist .venv/bin/python -m smol_assist.ingest --probe 600
```

Check the RTCM decoder against pyrtcm, an independent implementation of the
RTCM 10403 messages, on frames recorded from the caster. Record 10 minutes of
ephemeris frames (only those are kept; the file holds public broadcast data
and nothing about the account), then decode every frame with both:

```bash
sudo -u smol-assist mkdir -p /var/lib/smol-assist/capture
sudo -u smol-assist .venv/bin/python -m smol_assist.capture --seconds 600 \
    /var/lib/smol-assist/capture/BCEP00BKG0.rtcm3
sudo python3 -m venv /opt/smol-assist/.venv-test       # test tools, kept out of the service's venv
sudo /opt/smol-assist/.venv-test/bin/pip install -r requirements-test.txt
sudo -u smol-assist env SMOL_ASSIST_RTCM_CAPTURE=/var/lib/smol-assist/capture/BCEP00BKG0.rtcm3 \
    /opt/smol-assist/.venv-test/bin/python -m pytest -p no:cacheprovider tests/test_rtcm_pyrtcm.py -v -s
```

`--mount BCEP00CAS0` records the other stream. If the ingest service is
already streaming the same mountpoint, the caster may refuse a second
connection: stop the service for the capture, or record the other one.

## 4. Fetcher

```bash
sudo cp deploy/systemd/smol-assist-fetch.service deploy/systemd/smol-assist-fetch.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start smol-assist-fetch.service      # one pass now
journalctl -u smol-assist-fetch.service -n 30
sudo systemctl enable --now smol-assist-fetch.timer
```

## 5. Ingest

```bash
sudo cp deploy/systemd/smol-assist-ingest.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now smol-assist-ingest.service
journalctl -u smol-assist-ingest.service -f
```

Within a minute it reads the RINEX files already downloaded (one log line
per file, with counts: new, confirmed, duplicate, old, disputed, jump) and
connects to each mountpoint. Disputes and jumps are logged as warnings.

## 6. Web service

```bash
sudo cp deploy/systemd/smol-assist.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now smol-assist.service
```

Already running the earlier unit? Copy it again and `sudo systemctl restart
smol-assist.service`: it changes to one worker and trusts the proxy's
`X-Forwarded-For`.

Apache: add `deploy/apache/smol-assist.conf` inside the site's
`<VirtualHost *:443>`, then `sudo apachectl configtest
&& sudo systemctl reload apache2`. nginx: `deploy/nginx/smol-assist.conf`.

- **Two paths, one service.** The service answers at `/smol/assist/api/v1/`.
  Until 1.1.0 it was `/smol_assist/api/v1/`, and clients that store their
  path (the Smol Clocks) keep asking that one. Both examples map it onto the
  same socket and the new prefix; not a redirect, which those clients do not
  follow. A new deployment with no such clients can leave the old lines out.
- **The access log without the query string.** The front end's log would
  otherwise record each request's query, and with it the client's rounded
  position beside its address. The Apache example replaces the virtual
  host's own `CustomLog` line (keep its file name) with one that leaves the
  query out for `/smol/` and `/smol_assist/`; nginx's uses a `log_format`
  with `$uri` in place of `$request`. smol_tzinfo's Apache example has the
  same lines: on one site, keep one copy. Any other service on the site
  whose requests carry positions deserves the same.

```bash
curl -s https://assist.example.org/smol/assist/api/v1/ready
curl -s https://assist.example.org/smol/assist/api/v1/dataset
curl -s 'https://assist.example.org/smol/assist/api/v1/assist?content=fields&gnss=gps&lat=51.2&lon=-1.8'
curl -s https://assist.example.org/smol_assist/api/v1/ready    # the old path, the same answer
```

## 7. On one host

The service and its only client on the same machine, say the receiver's host:
nothing but that host asks it for assistance. Gunicorn then listens on the
loopback address itself, and the client speaks plain http to it. What
changes from the steps above:

- **§1 to §5 as they are.** The fetcher and the ingest service don't care who
  asks.
- **§6: the unit, with a drop-in; no front end.** Skip Apache or nginx, the
  certificate and the front end's access log. Gunicorn's own log already
  leaves out the query string.
- **One folder of configuration.** `/etc/smol-assist/` holds
  `smol-assist.toml` (the service's secrets) and `client.toml` (the client's
  position), each readable by its own account alone.
- **Service and client updated together.** With no front end, nothing maps
  the path before 1.2 (`/smol_assist/api/v1/`) onto the new one: a client
  from 1.1.0 or earlier gets 404 from a newer service, so update both at
  once.

Install the unit as in §6, then the drop-in
(`deploy/systemd/smol-assist-local.conf`). It binds Gunicorn to
`127.0.0.1:8000` in place of the Unix socket and turns
`SMOL_ASSIST_TRUST_PROXY` off: with no proxy in front, a client could
otherwise choose its own address for the rate limit through
`X-Forwarded-For`.

```bash
sudo install -d -m 0755 /etc/systemd/system/smol-assist.service.d
sudo install -m 0644 deploy/systemd/smol-assist-local.conf /etc/systemd/system/smol-assist.service.d/local.conf
sudo systemctl daemon-reload
sudo systemctl restart smol-assist.service
systemctl cat smol-assist.service | grep -- --bind      # 127.0.0.1:8000
curl -s http://127.0.0.1:8000/smol/assist/api/v1/ready
curl -s 'http://127.0.0.1:8000/smol/assist/api/v1/assist?content=fields&gnss=gps' | head -c 300; echo
```

Port 8000 is only an example; any free port will do, in both places. For
IPv6, bind `[::1]:8000` and use `http://[::1]:8000` in the client.

Then the client, as in `client/INSTALL.md`, with this in
`/etc/smol-assist/client.toml`:

```toml
[service]
server = "http://127.0.0.1:8000"
plain_http = true
```

Its unit is ordered after `smol-assist.service`. If a run comes before the
service is ready (just after boot), it ends with exit 4 and tries again a
minute later. The client's dry run checks the whole path:

```bash
cd /opt/smol-assist/client
sudo python3 -m smol_assist_client.inject --config /etc/smol-assist/client.toml --dry-run
```

It should report `service http://127.0.0.1:8000 gets position to 1 decimal`.
Even on its own host, the service gets only the rounded position (or none,
with `precision = "none"`): the client's settings decide that, wherever the
service runs.

Keep it on the loopback address. Plain http is only safe where nobody else is
on the path, which is why the client refuses it to any other host; to serve
other hosts, put the front end back (§6). Nothing needs a firewall rule:
Gunicorn on 127.0.0.1 can't be reached from outside. The rate limit (12 an
hour, `API.md`) sees every request as from one address, which one client
never comes near: it fetches about once per receiver start-up.

## Updating

Copy `smol_assist/` (and `wsgi.py`, `requirements.txt` if changed) to
`/opt/smol-assist/`, reinstall requirements if they changed, then
`sudo systemctl restart smol-assist-ingest.service smol-assist.service`. On
one host, if the unit's `ExecStart` changed, copy the change into the
drop-in too (§7). The
fetcher picks up new code at its next run.

## Renewing the token

Earthdata tokens expire. 14 days before, the fetcher logs a warning each run
and `/ready` reports `"auth": false` (readiness itself is not affected).
Generate a new token, paste it into `/etc/smol-assist/smol-assist.toml`, and
run `check`. A refused token stops each run at the first request; `/dataset`
then shows `last_run_ok: false`, and the RINEX datasets go stale as they
expire. NTRIP is not affected.
