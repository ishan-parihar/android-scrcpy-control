---
name: android-scrcpy-control
description: "One CLI for the whole Android phone from Linux: discover, connect, pair, mirror the screen, turn the camera into a host webcam. Use for android/scrcpy/QtScrcpy mentions, mirroring/controlling a phone from the computer, WiFi/USB connect, wireless debugging, adb-over-network, 'adb connect' failing, 'unauthorized'/'device offline' errors, pairing, finding the randomized adb port, screen sharing, remote control, phone-as-webcam, v4l2loopback, camera streaming — including previously working connections that break after IP/port changes."
compatibility: "Requires adb and scrcpy on PATH, plus a Wayland or X11 display for the mirror. The webcam path additionally needs v4l2loopback (v4l2loopback-dkms), v4l2-ctl and ffmpeg, and an Android 12+ phone. QtScrcpy is optional for its GUI. Python 3 for the bundled scripts; dnspython is optional and only improves mDNS parsing."
metadata:
  tier: execution
  dependencies: ["adb", "scrcpy"]
  capabilities: ["android_control", "android_webcam"]
  effects: ["network_connect", "process_launch"]
  canonical_status: canonical
  disposition: keep_specialist
  stability: stable
---

# Android control

Drive an Android device from Linux over USB or WiFi, using adb, scrcpy or
QtScrcpy, without needing to know the device's current IP or port.

## One command

Everything lives behind the `android` CLI:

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

Every subcommand takes `--json`, so it can be driven from another tool.

`references/protocols.md` documents the wire protocols behind each command:
how the port is found, how the two transports differ, and exactly how the
camera becomes a webcam.

## Detail (split for size)

The sections below were moved verbatim to references/ files to bring this SKILL.md under the size ideal; content is unchanged, only relocated:

- [The camera as a webcam](references/detail-1.md) (515 lines moved verbatim)
- [The Omarchy bar plugin](references/detail-2.md) (445 lines moved verbatim)
