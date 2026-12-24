# Automation: keeping the Android connection alive

The phone's wireless-debugging port is randomized and the phone's IP can
change. These units make that a non-event.

## Watcher service: reconnect when the device reappears

`~/.config/systemd/user/android-scrcpy-watch.service`:

```ini
[Unit]
Description=Keep the Android device connected over adb
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
# Reconnect, and if that fails, rediscover the port from scratch.
ExecStart=%h/.agents/skills/android-scrcpy-control/scripts/android-watch
TimeoutStartSec=120

[Install]
WantedBy=default.target
```

The watcher script loops forever. It asks the discovery layer for a live
endpoint, connects, and sleeps until the connection drops. When the phone
comes back with a new port, the next iteration finds it.

```bash
#!/usr/bin/env bash
# ~/.agents/skills/android-scrcpy-control/scripts/android-watch
set -u
SKILL_DIR="$HOME/.agents/skills/android-scrcpy-control/scripts"

while true; do
    # If a device is already authorized there is nothing to do.
    if adb devices | awk 'NR>1 && $2=="device"' | grep -q .; then
        sleep 20
        continue
    fi

    python3 "$SKILL_DIR/adb_connect.py" --host "${ANDROID_HOST:-}" >/dev/null 2>&1 || true
    sleep 30
done
```

Make it executable and enable it:

```bash
chmod +x ~/.agents/skills/android-scrcpy-control/scripts/android-watch
systemctl --user daemon-reload
systemctl --user enable --now android-scrcpy-watch.service
journalctl --user -u android-scrcpy-watch.service -f
```

Set `ANDROID_HOST` in `~/.config/environment.d/android.conf` to pin the
phone's address when it is stable, so the watcher does not have to sweep the
whole LAN:

```ini
ANDROID_HOST=192.168.1.8
```

## Launcher: mirror the screen in one keystroke

`android-mirror` discovers the live port, connects, and starts the mirror.
**scrcpy is the client** because it is fully scriptable and needs no GUI
automation:

```bash
android-mirror              # discover, connect, mirror
android-mirror --list       # show what discovery found, connect nothing
android-mirror --no-audio   # mirror without audio forwarding
android-mirror -- --max-size=1024   # pass extra arguments to scrcpy
```

The launcher lives at `scripts/android-mirror` inside the skill, and
`~/.local/bin/android-mirror` is a symlink to it. Run `scripts/install` to
recreate that symlink and the desktop entry:

```bash
scripts/install            # link the launcher, write the desktop entry
scripts/install --check    # report what is missing, change nothing
```

The launcher resolves its helper scripts relative to its own location, so the
symlink and the mirrored copies under the other agent directories all work.

`android-mirror --qt` is not available. The QtScrcpy GUI is started with
`scripts/qtscrcpy-launch`, which works around three packaging faults in the
Arch build (ABI-broken bundled Qt plugins, adb/server paths pointing at
non-existent upstream source-tree locations, and missing session variables).
QtScrcpy has no command-line arguments and only starts the mirror when the
device list entry is double-clicked, so use `android-mirror` (scrcpy) unless
the QtScrcpy-specific features are wanted.

## Desktop entry

`~/.local/share/applications/android-mirror.desktop`, written by
`scripts/install`:

```ini
[Desktop Entry]
Type=Application
Name=Android Mirror
Comment=Mirror the Android screen over the network
Exec=%h/.local/bin/android-mirror
Icon=phone
Terminal=false
Categories=Utility;RemoteAccess;
```

Then `update-desktop-database ~/.local/share/applications`.

## Enabling mDNS so discovery is fast

Discovery works without a resolver because the scripts query mDNS directly.
Enabling the resolver additionally lets `adb connect` accept a `.local`
hostname, which is handy interactively:

```bash
sudo systemctl enable --now avahi-daemon
sudo resolvectl mdns yes
```

Verify:

```bash
avahi-browse -at | grep adb
```

## Pairing once so the TLS transport needs no dialog

The TLS transport is the one that survives a reboot without a new pairing.
Pair it once, from the phone's Developer options screen:

1. Open **Developer options -> Wireless debugging -> Pair device with pairing
   code**. Note the port and the six-digit code.
2. On the host: `adb pair 192.168.1.8:PAIRING_PORT` and enter the code.
3. The pairing certificate is stored in the adb known-hosts file. Confirm with:

```bash
ls -la ~/.android/adb_known_hosts
```

After that, `adb connect` to the connect port succeeds with no prompt at all.
