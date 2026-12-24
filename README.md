# android-scrcpy-control

One CLI for the whole Android phone from Linux: discover, connect, pair,
mirror the screen, and turn the camera into a host webcam.

```bash
android status              # what is reachable right now
android doctor              # diagnose the whole setup
android discover            # find devices on the network
android wait                # wait for the phone, then connect it
android connect             # connect and authorize
android pair                # pair a TLS wireless-debugging device
android mirror              # mirror the screen
android webcam list         # what cameras the phone has
android webcam start        # turn the camera into a host webcam
android webcam stop         # stop the webcam stream
android webcam status       # is a frame actually flowing
android webcam sizes        # what capture sizes the phone supports
android webcam capture      # write a real frame to a PNG, and measure it
android shell -- ls /sdcard # run a command on the phone
android push / pull         # move files
```

Every subcommand takes `--json`, so it can be driven by another tool — the
[Omarchy Android Webcam bar plugin](https://github.com/ishan-parihar/omarchy-android-webcam)
is one such consumer.

## Requirements

- `adb` (`android-tools`) and `scrcpy` on `PATH`
- Python 3 for the bundled scripts (`dnspython` optional, improves mDNS parsing)
- Webcam path additionally: `v4l2loopback` (e.g. `v4l2loopback-dkms`),
  `v4l2-ctl`, `ffmpeg`, and an Android 12+ phone
- `scripts/verify-agent-load.py` additionally expects the agent harnesses it
  checks for (claude/codex/cursor under mise); it is a dev check, not needed
  to use the CLI

## Install

```bash
git clone https://github.com/ishan-parihar/android-scrcpy-control.git \
    ~/.agents/skills/android-scrcpy-control
~/.agents/skills/android-scrcpy-control/scripts/install
```

`scripts/install` symlinks `android` (and the mirror/desktop helpers) into
`~/.local/bin` and refreshes the agent skill copies. `scripts/install --check`
reports what is missing without changing anything.

Wireless debugging is the expected transport: the CLI finds the phone's
randomized adb port over mDNS, remembers the last address that worked, and
pairs with a 6-digit code when the TLS pairing has gone stale.

## Documentation

- `SKILL.md` — the command surface and when to use it
- `references/protocols.md` — the wire protocols: port discovery, the adb
  transports, and how the camera becomes a `/dev/video*` webcam
- `references/automation.md` — running the phone-watch and webcam stream
  under systemd
- `references/detail-*.md` — deep-dives split out of SKILL.md for size
- `scripts/validate.py` — the test suite (`python3 scripts/validate.py`)

## License

MIT — see [LICENSE](LICENSE).
