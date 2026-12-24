## Contents

- [The Omarchy bar plugin](#the-omarchy-bar-plugin)
- [The one hard problem this skill solves](#the-one-hard-problem-this-skill-solves)
- [When the phone is simply not there](#when-the-phone-is-simply-not-there)
- [A remembered address is not identity](#a-remembered-address-is-not-identity)
- [The two transports](#the-two-transports)
- [Workflow](#workflow)
- [1. Find the device and its live port](#1-find-the-device-and-its-live-port)
- [2. Connect, letting the script find the port](#2-connect-letting-the-script-find-the-port)
- [3. Mirror the screen](#3-mirror-the-screen)
- [4. Keep the connection alive](#4-keep-the-connection-alive)
- [Pairing the TLS transport](#pairing-the-tls-transport)
- [What pairing changes on the device](#what-pairing-changes-on-the-device)
- [Authorization (the plain 5555 transport)](#authorization-the-plain-5555-transport)
- [Troubleshooting](#troubleshooting)
- [Safety notes](#safety-notes)
- [Bundled scripts](#bundled-scripts)
- [Mirrors](#mirrors)
- [See also](#see-also)
- [References](#references)

## The Omarchy bar plugin

The webcam has a plugin for the Omarchy bar, so the phone's camera can be
started, stopped and configured without a terminal:

```bash
omarchy plugin add https://github.com/ishan-parihar/omarchy-android-webcam.git
omarchy plugin enable ishanp.android-webcam-pro
```

The plugin drives this skill's CLI and nothing else, so everything above
applies to it. Two things it does that are worth knowing about:

- The bar icon has three states, not two. Idle, live, and running with no
  picture. The third one matters because the phone's camera HAL releases
  the camera when the screen sleeps, which leaves a running process and a
  black buffer. A single "streaming" indicator cannot tell those apart,
  and one that says "streaming" while the phone is asleep is lying.
- The panel shows the host's own cameras, parsed from `pw-dump`, and can
  set the default. A phone that streams but is not the camera the system
  picks is a webcam no app will use.

The plugin reads the same settings file the service reads, so the two
cannot disagree about which camera is in use.

## The one hard problem this skill solves

Android 11+ "Wireless debugging" listens on a **randomized TCP port** that
changes every time the toggle is switched off and on. The port is advertised
over mDNS (`_adb-tls-connect._tcp.local`) but that advertisement is
transient, and on many Linux desktops mDNS resolution is disabled, so the
hostname is not resolvable and `adb mdns services` often returns nothing.

On this host that is exactly what happened: `avahi-daemon` was **disabled**,
so mDNS discovery silently returned nothing even though the phone was on the
same network. The fix is a subnet sweep that speaks the adb protocol
directly:

```bash
android discover --network        # fast: only the live hosts
android discover --network --full # every address, minutes
```

The sweep TCP-connects across the ephemeral port range and then probes
whatever answered with a `CNXN` packet. Only a real adb peer answers, so a
Chromecast or a router on port 5555 is rejected rather than mistaken for the
phone.

### When the phone is simply not there

A phone that is asleep, has Wireless debugging off, or has dropped off the
WiFi looks exactly the same from here: a port that refuses connections.
Retrying by hand is pointless, so `android wait` keeps looking:

```bash
android wait                       # look for 5 minutes
android wait --timeout 1800        # look for 30 minutes
android wait --network             # also sweep the subnet
```

On this host the phone was reachable only intermittently, answering on
`192.168.1.8:5555` for a few seconds at a time before going silent again.
A single `adb connect` would fail with "connection refused" even though
the phone was there a second earlier.

### A remembered address is not identity

`192.168.1.8` was the phone's address for weeks on this host. Then the
address was reassigned to a Google Cast device named "Bedroom TV" (MAC
`a8:71:16:af:b1:76`, which is "Earda Technologies"). A tool that trusts the
remembered address will happily try to talk to the television.

So the protocol probe always decides. A remembered address is only ever a
candidate.

### The two transports

| Transport | Service | Port | adb behaviour |
|---|---|---|---|
| Legacy plaintext | `_adb._tcp` | usually 5555, but can vary | answers `AUTH`, adb says `unauthorized` until the RSA key is accepted |
| Modern TLS | `_adb-tls-connect._tcp` | random every time | answers `STLS`, then needs the pairing certificate |

The single most useful diagnostic is the difference in adb's error text:

- `failed to connect to IP:PORT` - the port is **dead or wrong**. Find another.
- `failed to authenticate to IP:PORT` / device shows `unauthorized` - the port
  is **live** and adbd is talking. The RSA key just needs accepting on the phone.
- `error: protocol fault` - the endpoint is not speaking the adb protocol.

A stale port and a dead port are indistinguishable to `adb connect`, so this
skill probes candidates at the adb wire-protocol level first. The probe sends
a `CNXN` packet with the correct magic number (`0xB1A7B1BC`); adbd answers
`AUTH` (plaintext) or `STLS` (TLS). A wrong magic number gets no reply at all,
which is why a naive probe looks like a timeout on a perfectly healthy port.

## Workflow

### 1. Find the device and its live port

```bash
android discover
```

Add `--host 192.168.1.x` to target a specific device, `--scan` for a full TCP
sweep, `--network` for the subnet sweep, `--json` for machine-readable
output. Each result shows the transport
mode (`plain` or `tls`), which tells you which auth path applies.

If the phone is on USB, `adb devices` already lists it and no discovery is
needed. Skip to step 3.

### 2. Connect, letting the script find the port

```bash
android connect
```

The script probes candidates, prefers the TLS transport, connects with the
real `adb` binary, and waits for authorization. It caches the working
endpoint in `~/.cache/android-scrcpy-control/last-known.json` so later runs
start from a known-good port and only fall back to discovery when it dies.

Useful flags:

- `--host IP` - prefer this host.
- `--auth-timeout N` - how long to wait for the RSA dialog (default 25s).
- `--json` - structured output for scripting.

### 3. Mirror the screen

**scrcpy is the client.** It is fully scriptable and starts a working mirror
with one command:

```bash
android mirror               # mirror the screen
android-mirror              # the same, as a standalone command
android-mirror --list       # show what discovery found, connect nothing
android-mirror --no-audio   # mirror without audio forwarding
android-mirror -- --max-size=1024   # pass extra arguments to scrcpy
```

`android-mirror` finds the live port, connects, and runs:

```bash
scrcpy -s 192.168.1.8:5555 --turn-screen-off --stay-awake --show-touches
```

scrcpy needs a display. When launched from a terminal or a desktop entry the
session variables are missing and SDL fails with `Could not initialize SDL
video: No available video device`, so the launcher reads them from the
systemd user manager and falls back to probing the Wayland socket.

**QtScrcpy** (the GUI with a device list, multi-device and keymap support) is
available as a second client:

```bash
~/.agents/skills/android-scrcpy-control/scripts/qtscrcpy-launch
```

Do **not** run `qtscrcpy` directly on this host. The packaged QtScrcpy is
broken in three separate ways, all fixed by the launcher:

1. **Every bundled Qt plugin fails to load.** They were built against a
   different Qt5 than the system one:

   ```
   /usr/lib/qtscrcpy/plugins/imageformats/libqsvg.so: undefined symbol: _ZdlPvm, version Qt_5
   ```

   All 30 bundled plugins fail this way, including every QPA platform
   plugin, so QtScrcpy aborts with `Could not load the Qt platform plugin`.
   The system plugins under `/usr/lib/qt/plugins` are complete and load
   cleanly, so the launcher puts them **first** in `QT_PLUGIN_PATH`.

2. **The adb and scrcpy-server paths point at upstream source-tree
   locations that do not exist in a packaged install:**

   ```
   ../../../QtScrcpy/QtScrcpyCore/src/third_party/adb/linux/adb
   ../../../QtScrcpy/QtScrcpyCore/src/third_party/scrcpy-server
   ```

   The launcher pins the real locations:

   ```
   QTSCRCPY_ADB_PATH=/usr/lib/qtscrcpy/bin/adb
   QTSCRCPY_SERVER_PATH=/usr/lib/qtscrcpy/lib/qtscrcpy/scrcpy-server
   ```

3. **The session variables are missing** when QtScrcpy is launched from a
   terminal, a desktop entry or a systemd unit, so Qt cannot pick a display.
   The launcher reads them from the systemd user manager and falls back to
   probing the Wayland socket in `XDG_RUNTIME_DIR`.

The launcher also clears a **stale single-instance lock**. QtScrcpy allows one
instance per user, keyed by a local socket named `QtScrcpy-<user>`. A
force-killed instance leaves that socket behind, and every later launch then
silently exits without opening a window. The launcher removes the socket when
no live process owns it.

#### QtScrcpy has no command-line arguments

QtScrcpy accepts no options at all. It lists connected devices in a list
widget and only starts the mirror when that entry is **double-clicked**, so
starting the mirror through the GUI needs a click. Prefer `android-mirror`,
which uses scrcpy and needs no GUI automation.

#### The QtScrcpy config

QtScrcpy stores its settings in
`~/.local/share/QtScrcpy/QtScrcpy/config/`:

| File | Purpose |
|---|---|
| `config.ini` | app-wide settings, including `AdbPath` and `ServerPath` |
| `userdata.ini` | `IpHistory` and `PortHistory`, the IPs and ports it used |

`ServerPath` is the path **on the phone** where the server jar is pushed
(`/data/local/tmp/scrcpy-server.jar`), not a path on the host. The host-side
location is `QTSCRCPY_SERVER_PATH`, which the launcher sets.

The watcher service keeps `IpHistory` and `PortHistory` current, so the GUI
opens with the live endpoint already filled in.

### 4. Keep the connection alive

The port changes when the phone's wireless-debugging toggle is cycled, so a
connection that worked yesterday may be dead today. Three mechanisms keep this
from mattering:

- The discovery cache holds every endpoint seen so far, not just the last one,
  so a port that rotates back into use is found immediately.
- Every port this host has seen an adb endpoint on is recorded in
  `~/.cache/android-scrcpy-control/known-ports.json` and probed first on the
  next lookup. A newly randomized port is still found, because the connect
  script falls back to sweeping the ephemeral range that Android draws from.
- A systemd user service can watch for the device and reconnect when it
  reappears. See `references/automation.md`.

## Pairing the TLS transport

The TLS transport needs a pairing certificate, which `adb pair` writes to the
adb known-hosts store. Pairing needs the phone's **pairing port** (shown in
Developer options under "Wireless debugging -> Pair device with pairing code"),
which is different from the connect port, and the six-digit code shown on the
phone screen.

```bash
adb pair 192.168.1.8:PORT   # PORT from "Pair device with pairing code"
adb connect 192.168.1.8:PORT # PORT from the main Wireless debugging screen
```

The pairing code is the six-digit number on the "Pair device with pairing
code" screen, and it can be passed as the third argument instead of being
typed at the prompt.

Pairing is one-time. Afterwards `adb connect` to the TLS port works without
any dialog, because the host holds the paired certificate.

The bundled script finds the pairing port and drives the handshake:

```bash
# List pairing candidates the phone is currently advertising
python3 ~/.agents/skills/android-scrcpy-control/scripts/adb_pair.py --list

# Pair, discovering the port and prompting for the code
python3 ~/.agents/skills/android-scrcpy-control/scripts/adb_pair.py --host 192.168.1.8

# Pair with a port read from the phone, then connect immediately
python3 ~/.agents/skills/android-scrcpy-control/scripts/adb_pair.py \
    --host 192.168.1.8 --port 33071 --code 123456 --connect-port 33071
```

The pairing handshake itself (SPAKE2 key agreement, AES-128-GCM session
keys, X509 exchange) is left to the `adb pair` binary, which implements it
correctly. The script's job is to find the right port and supply the code.

If `adb connect` to the TLS port fails with
`Post-handshake SSL_peek failed [SSLV3_ALERT_CERTIFICATE_UNKNOWN]`, the host
has no pairing certificate for that device. Re-pair with `adb pair`; the
certificate is stored in the adb known-hosts file, not in `~/.android/adbkey`.

A `protocol fault` from `adb pair` means the port given was the **connect**
port rather than the pairing port. The connect port speaks TLS but not the
pairing protocol, so the handshake fails immediately.

### What pairing changes on the device

Three things happen when pairing succeeds, and they catch people out:

1. **The pairing port closes.** Android stops the pairing service as soon as
   the handshake completes, so the port that `adb pair` just used is dead
   immediately afterwards. That is expected, not a failure.
2. **The connect port is a different port.** The pairing port is never the
   connect port. After pairing, read the connect port from the phone's
   "Wireless debugging" main screen (it shows "IP address & port"), or let
   mDNS report it.
3. **The certificate is stored in `~/.android/adb_known_hosts.pb`**, a
   protobuf file keyed by the device's mDNS GUID. It is not in `~/.android/adbkey`
   and not in a file named `adb_known_hosts`. Confirm it landed with:

   ```bash
   ls -la ~/.android/adb_known_hosts.pb
   ```

The pairing certificate is keyed to the device's **GUID**, not to its IP
address or port, so it survives both an IP change and a port rotation. Once
paired, the TLS connect port needs no dialog, ever.

A pairing port discovered over mDNS shows up as `_adb-tls-pairing._tcp`. The
connect port shows up as `_adb-tls-connect._tcp`. They are distinct services
and the distinction matters: pairing to the connect port fails with a
protocol fault, while connecting to the pairing port fails with a TLS error.

## Authorization (the plain 5555 transport)

The legacy transport uses the RSA key in `~/.android/adbkey`. The phone shows
an "Allow USB debugging?" dialog the first time a key is seen.

**The dialog only appears when the phone is unlocked and on screen.** A
locked phone silently drops the request, and adb keeps saying `unauthorized`,
which looks like a network problem but is not.

If the dialog never appears, on the phone go to
**Developer options -> Revoke USB debugging authorizations**, then reconnect.
That forces the phone to forget the key and show the dialog again.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `failed to connect to IP:PORT` | Port is stale or wrong | Re-run discovery; the port was randomized |
| `failed to authenticate` / `unauthorized` | RSA key not accepted | Unlock the phone, accept the dialog, or revoke authorizations and retry |
| No dialog appears at all | Phone locked, or key revoked | Unlock, then Developer options -> Revoke USB debugging authorizations |
| `SSLV3_ALERT_CERTIFICATE_UNKNOWN` | No pairing certificate | Run `adb pair` with the pairing port and code |
| `adb mdns services` is empty | mDNS advertisement expired or mDNS disabled | Use the discovery script, or `--full-scan` |
| Hostname does not resolve | mDNS resolver off | `sudo systemctl enable --now avahi-daemon`, then `resolvectl mdns yes` |
| `adb devices` shows `offline` | Transport registered but idle | `adb disconnect` then reconnect |
| Device not on the expected IP | Phone moved to another network | Check `ip neigh` for the phone's MAC, or read the IP from the phone's WiFi screen |
| No port on the phone is open, but ping works | Wireless debugging is switched off on the phone | Turn it on under Developer options; the watcher keeps retrying until it returns |
| `adb pair` says `protocol fault` | That was the connect port, not the pairing port | Read the port from the "Pair device with pairing code" screen |
| `adb pair` says the code was rejected | The code expired or was mistyped | Generate a fresh code on the phone and retry |
| `qtscrcpy` aborts with `symbol lookup error` | The bundled Qt plugins are ABI-incompatible with the system Qt5 | Use `qtscrcpy-launch`, which puts the system plugins first |
| `qtscrcpy` aborts with `Could not load the Qt platform plugin` | No display in the environment | Use `qtscrcpy-launch`, which finds the Wayland socket |
| scrcpy says `Could not initialize SDL video` | No display in the environment | `android-mirror` sets the session variables; run it from the desktop instead of a bare terminal |
| `qtscrcpy` exits instantly and no window appears | A stale single-instance lock in `/tmp/QtScrcpy-<user>` | Use `qtscrcpy-launch`, which clears an unowned lock; or kill the old process |
| QtScrcpy lists the device but nothing happens | QtScrcpy needs a double-click to start the mirror | Double-click the entry, or use `android-mirror` (scrcpy) instead |
| The mirror starts but the screen is black | The server jar could not be pushed | Check `QTSCRCPY_SERVER_PATH` points at a readable `scrcpy-server` |

## Safety notes

- `adb shell` runs commands as the `shell` user on the phone. Treat it as
  remote code execution on someone else's device.
- `adb pair` and the wireless transports are reachable by anyone on the same
  WiFi. Pairing codes are short-lived, but a paired host stays trusted.
- Never run `adb root` or `adb remount` on a device you do not own.
- The full TCP sweep (`--full-scan`) touches every port on the target host.
  It is safe against the user's own phone, and noisy against anything else.

## Bundled scripts

| Script | Purpose |
|---|---|
| `scripts/android_cli.py` | The `android` command: the whole phone behind one CLI |
| `scripts/android_camera.py` | The camera-to-v4l2loopback protocol and its host checks |
| `scripts/adb_discover.py` | Find adb endpoints and classify their transport mode |
| `scripts/adb_connect.py` | Discover, connect and wait for authorization |
| `scripts/adb_pair.py` | Find the pairing port and complete TLS pairing |
| `scripts/android-mirror` | The launcher behind the `android-mirror` command |
| `scripts/install` | Put `android` and `android-mirror` on PATH, add the desktop entry |
| `scripts/qtscrcpy-launch` | Start QtScrcpy with the packaged build's failures worked around |
| `scripts/android-watch` | Loop that reconnects whenever the device reappears |
| `scripts/android-watch-phone` | Wait for the phone, then capture a frame from its camera as the proof |
| `scripts/validate.py` | Self-check for the skill's scripts; exits non-zero on failure |
| `scripts/trace.py` | Bind every requirement to a command and its observed result |
| `scripts/verify-agent-load.py` | Prove each agent can load the skill from its own directory |

All the Python scripts are standalone Python 3 with no third-party
dependencies. `dnspython` is used for mDNS parsing when present, and the
scripts fall back to adb's own mDNS cache when it is not.

The commands live inside the skill, not in `~/.local/bin`, so the skill is
the single source of truth. `~/.local/bin/android` and
`~/.local/bin/android-mirror` are symlinks to them, and `scripts/install`
recreates those symlinks and the desktop entry:

```bash
scripts/install            # link the commands, write the desktop entry
scripts/install --check    # report what is missing, change nothing
```

The commands find their helper scripts relative to themselves, so the
symlinks and the mirrored copies under the other agent directories all work.

After changing anything in the skill, run:

```bash
python3 ~/.agents/skills/android-scrcpy-control/scripts/validate.py
```

The validator checks the scripts against themselves. To check the skill
against the way it is actually used, run the trace, which drives the
public CLI and prints each requirement with the command that was run and
what it printed:

```bash
python3 ~/.agents/skills/android-scrcpy-control/scripts/trace.py
```

## Mirrors

The skill lives in `~/.agents/skills/android-scrcpy-control` and is
mirrored into the other agent directories, because an agent only loads a
skill from its own directory. `~/.claude/skills`, `~/.codex/skills` and
`~/.config/opencode/skills` get a full copy, while `~/.jcode/skills` and
`~/.cursor/skills` get a symlink, which cannot drift.

`scripts/install` keeps them in step and reports drift without changing
anything:

```bash
scripts/install --check    # report drift, change nothing
scripts/install            # repair it
```

The sync is destructive, so the installer refuses any target that is not
inside a `skills` directory or whose name is not the skill name. That
guard is checked by the validator against the exact shape that once made
the sync write into the parent of every mirror directory.

## See also

- `android-bridge` skill - rooted-device bridge with persistent TCP 5555 and
  Termux SSH. Use that when the device is rooted; this skill covers stock
  devices where the port is randomized.
- `references/automation.md` - systemd user units for auto-reconnect and a
  desktop launcher.

## References

Reachable detail files (linked so every reference is discoverable from this SKILL.md):

- [Automation: keeping the Android connection alive](automation.md)
- [The protocols behind `android`](protocols.md)

