# SmolAssist client: installation

The client on a Linux host with a u-blox receiver: Debian or Ubuntu, systemd,
the system's Python, chrony for the time. The model:

- **Watched, or checked every minute: one or the other.**
  - `smol-assist-client-watch.service` (recommended) runs all the time and
    watches the receiver: gpsd's TPV reports in gpsd mode, NAV-STATUS every
    2 s in serial mode. Two seconds after the fix goes (a reset, a cold
    boot, the antenna lost), it checks the receiver and assists it: seconds
    after a reset, not up to a minute.
  - `smol-assist-client.timer` starts the oneshot `smol-assist-client.service`
    20 seconds after boot and every minute after: no process left running,
    but up to a minute late.

  Either way a check asks the receiver whether it has a fix: with one it ends
  there and sends nothing. Without one it fetches assistance and writes it,
  but only once per receiver start-up and again when that set is due (the
  service's `expires`, at least 5 minutes on), and 5 minutes after a failed
  fetch or a session in which the receiver took no ephemeris (an hour if it
  takes none of these messages): it remembers this in
  `/var/lib/smol-assist-client/`, which both share. Nothing is logged while
  the receiver has a fix.
- **No account of its own.** The unit runs under a transient user
  (`DynamicUser=`) with the file system read-only. It needs only the network
  and gpsd's socket (or, in serial mode, the device).
- **One configuration file,** `/etc/smol-assist/client.toml`, root's alone
  (0600): it holds the receiver's precise position. systemd gives the service
  a private copy (`LoadCredential=`), so the service's user never reads the
  file itself.
- **Two ways to the receiver.** `gpsd` mode (the default) goes through gpsd,
  which keeps the device: anything else reading from gpsd carries on.
  `serial` mode opens the device itself, exclusively, for a receiver nothing
  else uses; the watcher then holds it the whole time.
- **Standard library only.** The client uses the service's MGA encoder
  (`service/smol_assist/ubx_mga.py`), copied beside it; nothing to install
  from PyPI.

Commands are run from this folder, `client/`, in a checkout of the repository.

## 1. Packages

```bash
sudo apt install python3 chrony
python3 --version          # 3.11 or later (tomllib); on 3.9 or 3.10: sudo apt install python3-tomli
chronyc tracking           # "Leap status : Normal" once synchronised
```

gpsd mode also needs gpsd, running, allowed to write to the receiver (not
started with `-b`):

```bash
sudo apt install gpsd      # includes both gpsd and ubxtool on Ubuntu
ubxtool -p MON-VER         # gpsd passes UBX both ways
```

## 2. Application

```bash
sudo install -d -o root -g root -m 0755 /opt/smol-assist/client /opt/smol-assist/service/smol_assist
sudo cp -a smol_assist_client /opt/smol-assist/client/
sudo cp ../service/smol_assist/__init__.py ../service/smol_assist/ubx_mga.py /opt/smol-assist/service/smol_assist/
```

The client finds the encoder in `../service` from its own folder, so keep
that layout. Root owns the files, so the service cannot change its own code.

Optional, the host tests, from the checkout (a simulated receiver, gpsd and
service; no network):

```bash
sudo apt install python3-pytest
python3 -m pytest -q tests
```

## 3. Configuration

```bash
[ -d /etc/smol-assist ] || sudo install -d -o root -g root -m 0755 /etc/smol-assist
sudo install -o root -g root -m 0600 deploy/client.toml.example /etc/smol-assist/client.toml
sudoedit /etc/smol-assist/client.toml
```

With the service on this host the folder is already there (root:smol-assist,
0750), and the first line leaves it so: `client.toml` sits beside
`smol-assist.toml`, root's alone, and systemd reads it as root.

Set, at least:

- **`[service] server`**: the SmolAssist service to ask. There is no
  default: run your own (`../service/INSTALL.md`) or use one you trust. Over
  `https://` to any host; over plain `http://` only to a service on this
  host (127.0.0.0/8, `[::1]` or `localhost`), and only with
  `plain_http = true`. Anything else is refused, as are redirects. For a
  service on this host: `../service/INSTALL.md`, §7.
- **`[receiver] mode`**: `gpsd` or `serial`, and in serial mode `device`.
- **`[position]`**: `latitude`, `longitude`, `height_m` (**height above the
  WGS84 ellipsoid**, not above sea level) and `accuracy_m` (metres). They go
  to the receiver only.
- **`[privacy] precision`**: how many decimals of the position the service
  is told (1, about 11 km, by default; `"none"` sends no position). Read the
  comment in the file: this is the one setting that decides what leaves the
  host.

The client refuses a file that anyone but its owner can change, and names any
key it does not know. Check the settings, the time and the service without
touching the receiver (`--dry-run` fetches and builds, and writes nothing):

```bash
cd /opt/smol-assist/client
sudo python3 -m smol_assist_client.inject --config /etc/smol-assist/client.toml --dry-run
```

The first line shows what was understood, e.g. `settings: gpsd 127.0.0.1:2947;
service https://assist.example.org gets position to 1 decimal; window 2,
transit 0.2 s`. Then check the
service's ready-made frames against the fields (writes nothing either):

```bash
sudo python3 -m smol_assist_client.validate --config /etc/smol-assist/client.toml
```

Then write to the receiver once, with its fix still there (`--force`; it
keeps what it has if that is newer), and see every frame answered:

```bash
sudo python3 -m smol_assist_client.inject --config /etc/smol-assist/client.toml --force --timing
```

Expect `accepted` equal to the frames sent plus two (time and position),
`refused 0, unacknowledged 0`. Frames that keep needing a second write, or a
run much longer than a few seconds, call for `[pacing] window` (the comment
in the file).

## 4. Units

Copy all three; then enable one of the two ways (4a or 4b).

```bash
sudo cp deploy/smol-assist-client-watch.service deploy/smol-assist-client.service \
        deploy/smol-assist-client.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

Serial mode: the transient user must be able to open the device. Uncomment
`SupplementaryGroups=dialout` in the unit you use (for a device owned by
group `dialout`), and make sure nothing else holds the device.

### 4a. Watched (recommended)

```bash
sudo systemctl enable --now smol-assist-client-watch.service
journalctl -u smol-assist-client-watch.service -f
```

It logs `watching the receiver …` and `the receiver has a fix`. Then
cold-start the receiver (in gpsd mode: `ubxtool -p COLDBOOT`): within a
few seconds `the receiver has had no fix for 2 s: checking it`, then `no
fix: the receiver started since it was last assisted`, the fetch, `sent …,
accepted …`, and `the receiver has a fix` again. A fix gone for less than
2 s is not logged (gpsd reports such dropouts now and then for a receiver
that keeps its fix); `LogLevelMax=debug` shows them. Starting it stops the
timer (`Conflicts=`). gpsd restarted, or the device unplugged: it says so
and tries again every few seconds, up to every 30 s.

### 4b. Every minute

```bash
sudo systemctl start smol-assist-client.service
journalctl -u smol-assist-client.service -n 20
sudo systemctl enable --now smol-assist-client.timer
```

With a fix the run ends and logs nothing. To see a real run, cold-start
the receiver and wait for the next minute, or start the service at once,
then read the journal: `no fix: the receiver started since it was last
assisted`, the fetch, and `sent …, accepted …`.

### Logging

Both units keep notice and above (`LogLevelMax=notice`): what fetched or
failed, and (watched) the fix coming and going. Checks that fetch nothing
are at debug and dropped; `sudo systemctl edit <unit>` with
`[Service]` and `LogLevelMax=debug` shows them.

### Switching

To the timer: `sudo systemctl disable --now smol-assist-client-watch.service`,
then 4b. To the watcher: `sudo systemctl disable --now
smol-assist-client.timer`, then 4a. `smol-assist-client.service` can be
started by hand alongside either.

## Updating

Copy `smol_assist_client/` (and `ubx_mga.py` if the service's encoder
changed) to `/opt/smol-assist/`. The timer's next run uses them; the
watcher after `sudo systemctl restart smol-assist-client-watch.service`. A new key in
`deploy/client.toml.example` has a default, so the installed file keeps
working; copy the key across to change it.

## Exit status

| Code | Meaning | The unit |
| --- | --- | --- |
| 0 | Done, or the receiver has a fix | Ends |
| 1 | The receiver refused frames, some had no MGA-ACK, or it did not take the time (then nothing else is sent) | Fails. If any ephemeris was taken, remembered as assisted: no new set until it is due or the receiver restarts. Otherwise tried again in 5 minutes, or an hour if every refusal says the receiver does not take these messages |
| 2 | Bad arguments or configuration | Fails every minute until the file is fixed |
| 3 | This host's time is not trusted (chrony not synchronised): nothing sent | Fails; the next minute tries again (just after boot) |
| 4 | The service, gpsd or the receiver could not be reached | Fails; the receiver: next minute; the service: 5 minutes, or its `Retry-After` |
