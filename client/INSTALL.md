# smol-assist client: installation

`smol-assist-inject` on a Linux host with a u-blox receiver: Debian or
Ubuntu, systemd, the system's Python, chrony for the time. The model:

- **One oneshot unit and a timer.** `smol-assist-client.timer` starts
  `smol-assist-client.service` two minutes after boot and every 15 minutes
  after the last run. A run asks the receiver whether it has a fix: with one
  it ends there and sends nothing; without one it fetches assistance and
  writes it to the receiver.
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
  else uses.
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
sudo apt install gpsd gpsd-clients
gpspipe -w -n 5            # the receiver's reports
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

- **`[service] server`**: the smol-assist service to ask. There is no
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

## 4. Unit and timer

```bash
sudo cp deploy/smol-assist-client.service deploy/smol-assist-client.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start smol-assist-client.service
journalctl -u smol-assist-client.service -n 20
sudo systemctl enable --now smol-assist-client.timer
```

With a fix the run logs `the receiver has a fix: nothing to do` and ends. To
see a real run, cold-start the receiver first (in gpsd mode:
`ubxtool -p COLDBOOT`), then start the service and read the journal.

Serial mode: the transient user must be able to open the device. Uncomment
`SupplementaryGroups=dialout` in the unit (for a device owned by group
`dialout`), and make sure nothing else holds the device.

## Updating

Copy `smol_assist_client/` (and `ubx_mga.py` if the service's encoder
changed) to `/opt/smol-assist/`. The next run uses them. A new key in
`deploy/client.toml.example` has a default, so the installed file keeps
working; copy the key across to change it.

## Exit status

| Code | Meaning | The unit |
| --- | --- | --- |
| 0 | Done, or the receiver has a fix | Ends |
| 1 | The receiver refused frames, or some had no MGA-ACK | Fails; the timer tries again |
| 2 | Bad arguments or configuration | Fails; fix the file |
| 3 | This host's time is not trusted (chrony not synchronised): nothing sent | Restarts a minute later |
| 4 | The service, gpsd or the receiver could not be reached | Restarts a minute later |
