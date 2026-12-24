# The protocols behind `android`

## Contents

- [The layers](#the-layers)
- [Protocol 1: finding the phone](#protocol-1-finding-the-phone)
  - [The subnet sweep](#the-subnet-sweep)
  - [The address trap](#the-address-trap)
- [Protocol 2: the two transports](#protocol-2-the-two-transports)
- [Protocol 3: the screen mirror](#protocol-3-the-screen-mirror)
- [Protocol 4: the camera as a webcam](#protocol-4-the-camera-as-a-webcam)
  - [The v4l2loopback subtlety](#the-v4l2loopback-subtlety)
  - [Constraints scrcpy enforces](#constraints-scrcpy-enforces)
  - [Verifying it actually works](#verifying-it-actually-works)
  - [The format has to be pinned first](#the-format-has-to-be-pinned-first)
  - [The phone has to support the size](#the-phone-has-to-support-the-size)
  - [One camera at a time](#one-camera-at-a-time)
- [Protocol 5: the companion app (optional)](#protocol-5-the-companion-app-optional)
- [What each command does](#what-each-command-does)

This is the contract the CLI implements. Everything here was verified on this
host against a Redmi Note 8 Pro running Android 13.

## The layers

```
   your terminal
        |
   android CLI  (android_cli.py)
        |
        +-- adb_discover.py    find the phone and its live port
        +-- adb_connect.py     authorize and hold the connection
        +-- adb_pair.py        TLS pairing for stock wireless debugging
        +-- android_camera.py  camera -> v4l2loopback
        |
   adb server (host)  <--TCP-->  adbd (phone)
        |
   scrcpy-server.jar (phone)  -->  H.264 / H.265 over the adb socket
        |
   scrcpy (host)  -->  window          (screen mirror)
                  -->  v4l2loopback    (camera as webcam)
```

## Protocol 1: finding the phone

Android's wireless debugging picks a **random port in the ephemeral range**
(32768-60999) every time the toggle is cycled. The port is announced over
mDNS as `_adb-tls-connect._tcp`, and the pairing port separately as
`_adb-tls-pairing._tcp`.

There are three ways to learn the port, and the CLI tries them in order of
cost:

| Source | Cost | Works when |
|---|---|---|
| remembered state | instant | the phone has been seen before and did not move |
| mDNS (`mdns-scan`, `avahi-browse`, adb's own cache) | ~6 s | the mDNS responder is reachable |
| subnet sweep | minutes | everything else |

### The subnet sweep

The sweep is the fallback that matters, because mDNS is the first thing to
break. It fails when:

- `avahi-daemon` is disabled or crashed. On this host it was **disabled**,
  which silently broke discovery while the phone was perfectly reachable.
- the phone joined a different network and got a different IP.
- a VPN or a different subnet moved the phone out of the announced range.

The sweep works in two stages, and the second stage is what makes it
reliable:

1. **TCP connect** across every host in the subnet x every port in the
   ephemeral range. This is only a filter. A successful connect proves
   something is listening, nothing more. The router answers on port 5555,
   the Chromecast answers on 8008, and neither is a phone.
2. **The adb protocol probe** on every port that answered. The client sends
   a `CNXN` packet and reads the reply. The reply's first four bytes say
   what the peer is:

   | Reply | Meaning |
   |---|---|
   | `AUTH` | plain adb, an RSA handshake is required |
   | `STLS` | TLS adb, the wireless-debugging transport |
   | `CNXN` | plain adb, already authorized on this host |

   Anything else is not adb and is discarded.

This is why the sweep does not confuse a Chromecast for a phone: the
Chromecast never answers with `AUTH`, `STLS` or `CNXN`.

### The address trap

A remembered IP is not proof of identity. On this host `192.168.1.8` was the
phone for weeks, then the address was reassigned to a Google Cast device
named "Bedroom TV". A tool that trusts the remembered address will happily
try to talk to the television.

So the CLI always confirms the transport with the protocol probe, and it
never treats a remembered address as authoritative. `adb_discover.py` keeps
the remembered address only as a *candidate*, and the probe decides.

## Protocol 2: the two transports

| | plain | TLS |
|---|---|---|
| port | 5555, fixed | randomized |
| setup | phone must already run adbd on TCP | wireless debugging toggle |
| authorization | RSA prompt once, then remembered | pairing code, then remembered |
| phone state | needs root for a boot-persistent adbd | stock, no root |
| speed | slightly faster | TLS handshake on connect |

A rooted phone can be made to serve adbd on 5555 at boot with a
`service.d` script, which removes the toggle from the workflow entirely:

```sh
resetprop service.adb.tcp.port 5555
stop adbd
start adbd
```

The CLI speaks both. `adb_discover.py` classifies each endpoint by the
banner it gets back, and `adb_connect.py` handles whichever it finds.

## Protocol 3: the screen mirror

Plain scrcpy over the adb transport:

```bash
scrcpy -s 192.168.1.8:5555 --turn-screen-off --stay-awake --show-touches
```

The host pushes `scrcpy-server.jar` to the phone, the server captures the
display with MediaProjection, encodes it with the hardware encoder
(VA-API on the host decodes it), and streams it back.

Requirements the CLI handles:

- a display must exist. scrcpy needs `WAYLAND_DISPLAY` or `DISPLAY`, and a
  bare terminal or a desktop entry does not have them. The CLI reads them
  from `systemctl --user show-environment` and falls back to probing
  `$XDG_RUNTIME_DIR/wayland-*`.

## Protocol 4: the camera as a webcam

This is the one that is not obvious.

```
   phone camera2
        |
   scrcpy-server.jar asks camera2 for frames
        |
   hardware H.264 encoder on the phone
        |
   adb TCP socket
        |
   scrcpy on the host decodes
        |
   v4l2loopback device  /dev/video0
        |
   any app that opens a camera: Zoom, Meet, Chrome, OBS
```

The two options that make it work:

- `--video-source=camera` makes the on-device server open the **camera**
  instead of the display. This needs **Android 12+** (API 31). Before
  Android 12 there is no way to ask the phone for a camera stream, so this
  is a hard floor, not a preference.
- `--v4l2-sink=/dev/video0` sends the decoded frames to a v4l2loopback
  device instead of a window. The loopback device then looks exactly like a
  webcam to every other program.

The full command:

```bash
scrcpy -s 192.168.1.8:5555 \
  --video-source=camera \
  --camera-facing=back \
  --camera-size=1280x720 \
  --camera-fps=30 \
  --v4l2-sink=/dev/video0 \
  --v4l2-buffer=120 \
  --video-bit-rate=8M \
  --no-window --no-audio
```

### The v4l2loopback subtlety

The module has to be configured with **`exclusive_caps=0`** on this host:

```
# /etc/modprobe.d/v4l2loopback.conf
options v4l2loopback devices=1 exclusive_caps=0 card_label="Android Webcam" video_nr=0
```

The two modes differ in what the device advertises, and that decides which
applications can see it:

| Mode | Advertises | When it appears in a camera picker |
|---|---|---|
| `exclusive_caps=0` | Capture **and** Output | always, even before the stream starts |
| `exclusive_caps=1` | Output only, then Capture only once a producer attaches | only while the stream runs |

Upstream scrcpy recommends `exclusive_caps=1` for Chrome and WebRTC,
because some applications refuse to open a device that advertises output
as well as capture. The cost is that the camera is invisible until the
stream is live, so an app that opens the camera at startup finds nothing.

This host runs `exclusive_caps=0`, so the device always reports both and
is always listed. The effective setting and the advertised capabilities are
both checkable:

```bash
cat /sys/module/v4l2loopback/parameters/exclusive_caps
v4l2-ctl -d /dev/video0 --all | grep -A4 "Device Caps"
```

`card_label` matters too. Browsers and conferencing apps enumerate cameras
by label, so `"Android Webcam"` is what shows up in the picker instead of
`v4l2 loopback`.

### Constraints scrcpy enforces

From the upstream camera documentation, these combinations are errors and
the CLI must never produce them:

- `--camera-id` and `--camera-facing` are mutually exclusive. The id
  already determines the camera, so passing both is rejected.
- `--camera-size` is mutually exclusive with `--max-size` and
  `--camera-ar`. The size is already determined.
- `--video-source=camera` switches the audio source to the microphone by
  default, as if `--audio-source=mic` had been passed. The CLI passes
  `--no-audio` unless audio was explicitly asked for.

### Verifying it actually works

A running scrcpy process is not proof. The proof is a frame:

```bash
# the device reports the input state
v4l2-ctl -d /dev/video0 --all | grep "Video input"
#   Video input : 0 (loopback: no signal)   <- nothing is flowing
#   Video input : 0 (loopback: ok)          <- frames are arriving

# and an actual image
ffmpeg -f v4l2 -i /dev/video0 -frames:v 1 -y /tmp/frame.png
```

The driver says `ok`, not `signal`, when the signal is present.

`android webcam status` reports the sink state and exits nonzero when a
stream is running but no signal is arriving. `android webcam capture`
writes a real frame to a PNG, which is the strongest check there is.
`android doctor` reports whether the module is loaded, whether the sink
exists and what format it is pinned to.

### The format has to be pinned first

A v4l2loopback device with no negotiated format cannot be read from. The
writer side works, the signal shows up, and then a reader fails with:

```
VIDIOC_STREAMON returned -1 (Input/output error)
```

That is what a conferencing app reports as a camera that will not work.
The device has to be pinned to one format before the stream starts:

```bash
sudo v4l2loopback-ctl set-caps /dev/video0 YU12:1280x720
cat /sys/devices/virtual/video4linux/video0/format
#   YU12:1280x720@30
```

The sysfs write needs root, so it is a one-time step. The size has to
match the size the stream uses, so the format is pinned to the same
`--size` that `android webcam start` will use. `android doctor` reports
the pinned format and lists the fix when there is none.

The size match is not cosmetic. A writer that opens the device at a
different size clears the pin, and the device goes back to being
unreadable. `android webcam start` therefore refuses a size it cannot
pin, rather than starting a stream that nothing can read. To change the
stream size, pin the new size with root first and then start the stream
with the same `--size`.

### The phone has to support the size

scrcpy passes the requested camera size straight through to the phone
without checking it. The server asks the camera for that exact size, and
when the camera cannot produce it the capture session fails. There is no
fallback, because `CameraCapture.applyNewVideoConstraints` returns false
when an explicit size was set, so the server cannot downsize on error.

That makes an unsupported size a stream that starts and then dies.
`android webcam start` asks the phone for its supported sizes and
refuses a size that is not on the list, and `android webcam sizes`
prints them.

The frame rate is checked the same way. The server sets
`CONTROL_AE_TARGET_FPS_RANGE` to exactly the requested rate, so a
camera that cannot do it may clamp the request or fail the session,
depending on the phone. The rates the phone reports come from
`CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES`, which the server prints as a
set such as `fps={7.5, 15, 30, 60}`.

### One camera at a time

scrcpy's camera source holds the camera. Only one stream can be running, so
`android webcam start` stops any existing stream first unless
`--keep-existing` is given.

## Protocol 5: the companion app (optional)

A purpose-built app on the phone can serve the camera over a different
transport, described in the `android-webcam` project's
`docs/companion-protocol.md`. It speaks JSON lines over an `adb forward` to
an abstract socket:

```
phone: LocalServerSocket("android-webcam-companion")
host:  adb forward tcp:7878 localabstract:android-webcam-companion
```

One request per line, one response per line. Every response echoes `cmd`,
carries `ok`, and carries `proto`.

It is optional and independent. The scrcpy path above is the supported one.

## What each command does

| Command | Protocol used |
|---|---|
| `android status` | adb device list, plus the host camera capabilities |
| `android discover` | protocols 1 |
| `android connect` | protocols 1 and 2 |
| `android pair` | the TLS pairing handshake |
| `android mirror` | protocol 3 |
| `android webcam list` | the camera2 camera list, fetched over adb |
| `android webcam start` | protocol 4 |
| `android webcam stop` | finds and kills the camera stream |
| `android webcam status` | the v4l2 sink state |
| `android shell/push/pull` | plain adb |
| `android doctor` | every check above |
| `android watch` | protocol 1, in a loop |
