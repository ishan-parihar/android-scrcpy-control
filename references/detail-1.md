## Contents

- [The camera as a webcam](#the-camera-as-a-webcam)
- [The v4l2loopback rule](#the-v4l2loopback-rule)
- [The format has to be pinned](#the-format-has-to-be-pinned)
- [The last frame survives the stream stopping](#the-last-frame-survives-the-stream-stopping)
- [The phone has to support the size](#the-phone-has-to-support-the-size)
- [The phone has to be awake](#the-phone-has-to-be-awake)
- [Which camera is free](#which-camera-is-free)
- [The settings file](#the-settings-file)
- [Proving it works](#proving-it-works)
- [A frame can be valid and still be nothing](#a-frame-can-be-valid-and-still-be-nothing)
- [Checking the host side without the phone](#checking-the-host-side-without-the-phone)
- [Proving it with the real phone](#proving-it-with-the-real-phone)
- [Keeping the webcam up as a service](#keeping-the-webcam-up-as-a-service)

## The camera as a webcam

This needs **Android 12+** on the phone (scrcpy asks the phone for camera
frames through camera2, which only exists from Android 12), plus
`v4l2loopback` on the host.

```bash
android webcam list                     # what cameras the phone has
android webcam sizes                    # what capture sizes they support
android webcam start --facing back     # stream into /dev/video0
android webcam status                   # is a frame arriving
android webcam stop
```

The choices can be kept in a file, so a service that restarts the stream
comes back with the camera the user picked:

```bash
android webcam start --settings ~/.local/state/android-scrcpy-control/webcam-settings.json
```

See [The settings file](#the-settings-file) below for the format.

`start` runs in the foreground by default, which is what you want when a
terminal is dedicated to it. Add `--background` to detach it instead, so
the terminal stays free while the webcam is live:

```bash
android webcam start --facing back --background
android webcam status        # shows the pid and whether a frame is arriving
android webcam stop          # stops it again
```

The detached stream writes to
`~/.local/state/android-scrcpy-control/webcam.log`, so a failure can still
be read after it exits.

Under the hood it is one scrcpy command:

```bash
scrcpy -s 192.168.1.8:5555 \
  --video-source=camera \
  --camera-facing=back --camera-size=1280x720 --camera-fps=30 \
  --v4l2-sink=/dev/video0 --v4l2-buffer=120 --video-bit-rate=8M \
  --no-window --no-audio
```

`--video-source=camera` makes the on-device server open the camera instead
of the display. `--v4l2-sink` sends the decoded frames to a v4l2loopback
device, which then looks exactly like a webcam to Zoom, Meet, Chrome or
OBS.

### The v4l2loopback rule

The device must advertise **Video Capture** so that conferencing apps can
open it as a camera. The `exclusive_caps` module parameter decides what
the node claims, and the two modes behave very differently — measured on
this host, not just read from the docs:

```
# /etc/modprobe.d/v4l2loopback.conf
options v4l2loopback devices=1 exclusive_caps=1 max_buffers=16 card_label="Android Webcam" video_nr=0
```

`max_buffers` matters as much as `exclusive_caps`: the buffer pool is
shared between readers and the default of 2 starves a second consumer.
With 2, one reader (the panel's ffplay preview, a status probe, a
browser) can hold every buffer and the next open fails `EBUSY` —
Chromium reports that as `NotReadableError: Could not start video
source`.  16 leaves room for a browser, the preview and the frame
probes at once; verified with three concurrent ffmpeg readers plus
`webcam capture`.

- `exclusive_caps=0` advertises **Capture and Output together, always**.
  `ffplay`, `ffmpeg` and PipeWire all open it happily — and Chromium
  browsers enumerate **zero** cameras. Chrome, Brave, Zen and therefore
  Meet/Zoom in a tab skip any device whose caps include output, treating
  it as a mem2mem device. This was verified with Playwright:
  `enumerateDevices()` returned no videoinput at all.
- `exclusive_caps=1` reports **Output only** until a reader attaches,
  then **Capture only**. Chromium's enumeration open is itself the
  attach, so the device appears in camera pickers and `getUserMedia`
  returns real frames (verified: 1280x960@30 from the 1920x1440 stream).
  The cost is that the node is output-only when nothing holds it, which
  is exactly the state a picker should not offer anyway.

The earlier note here had the trade-off backwards: `=0` does not make
the device "always visible" — it makes it visible to everything except
the browsers that matter most. `=1` is the mode this setup runs, and it
is also upstream scrcpy's recommendation for Chrome/WebRTC.

The one real casualty of `=1` is Iriun Webcam, which could not enumerate
the node in that mode; Iriun has since been uninstalled on this host.

On this host the module is loaded with `exclusive_caps=1`; while the
stream runs the device reports:

```
Capabilities     : 0x85200001
		Video Capture
	Device Caps      : 0x05200001
		Video Capture
```

Verify the effective setting with:

```bash
cat /sys/module/v4l2loopback/parameters/exclusive_caps
v4l2-ctl -d /dev/video0 --all | grep -A4 "Device Caps"
```

Changing the parameter needs a module reload with no stream running:
`systemctl --user stop android-webcam.service`, then
`rmmod v4l2loopback && modprobe v4l2loopback`, then start the service
again.

`card_label` is what makes it appear as "Android Webcam" in a camera
picker rather than "v4l2 loopback".

### The format has to be pinned

This is the part that is easy to miss and hard to debug. A v4l2loopback
device with **no negotiated format** cannot be read from at all. The
writer side works fine, the signal even shows up, and then a reader
fails with:

```
VIDIOC_STREAMON returned -1 (Input/output error)
```

That is the error a conferencing app shows as "camera not working".

**The reader and the writer have to agree on the frame size.** If they
do not, the reader expects one size and gets another, so no frame ever
completes and the read only ends when it times out. This was measured
on this host: a writer at 1280x720 into a device set to 8192x8192
produced no frame at all, and the same writer at 8192x8192 produced a
full image.

So `android webcam start` looks at the size the device is already set
to and uses that size for the stream:

```bash
$ android webcam start --background
[android] using 8192x8192 instead of 1280x720: the device is set to
8192x8192 and a reader will be told that size, so the stream uses it
```

That works with no root at all, because the device already has a size
for a reader to be told.

**The size can be set through the V4L2 API, which needs no root.** A
size that does not fit the device is changed, not refused:

```bash
$ android webcam start --facing back --background
[android] set the loopback format to YU12:1280x720
```

The write is a `VIDIOC_S_FMT` on the device node, which the owner of the
node can do. The sysfs file that used to be the way to set it is root
only, and in v4l2loopback 0.15.4 it only accepts an fps change anyway:
`attr_store_format()` parses `@num/den` and returns `-EINVAL` for
anything else, so `v4l2loopback-ctl set-caps` exits 0 and leaves the
size alone. That command is not the way to set the size.

One control has to be turned off first. `keep_format` locks the size
against every `VIDIOC_S_FMT`, so the driver keeps the size it was created
with no matter what a producer asks for. On this host it was on, which
is why the device stayed at 8192x8192 while the phone's largest size was
4640x3472. It is cleared automatically before the size is set:

```bash
v4l2-ctl -d /dev/video0 --all | grep keep_format
#   keep_format 0x0098f900 (bool)   : default=0 value=0
```

**The phone has to support the size.** scrcpy does not check this. The
server takes the requested size as given and asks the camera for it, and
when the camera cannot produce it the capture session fails. So the
skill asks the phone what it supports and refuses a size that is not on
the list.

The size has to match the size the stream will use. `android doctor`
reports the format and complains when there is none. The format is read
from sysfs first and from the V4L2 API second, because the driver
returns an empty sysfs format whenever no process holds the device open,
even when the device still has a size.

### The last frame survives the stream stopping

"A loopback device keeps the last frame it was given" was half true. The
driver keeps the frame only while a writer is attached, and it frees the
buffers when the last writer closes the device, so a read after the
stream stopped fails with `VIDIOC_STREAMON` returning an input/output
error rather than returning the stored frame. Measured on this host:
`keep_format` off, the capture failed; `keep_format` on, the capture
returned a real image.

So `android webcam start` turns `keep_format` on after the size is set.
The same control locks the size, so it is turned on last, after the size
is in place.

### The phone has to support the size

scrcpy does not check this. The server takes the requested size as given
and asks the camera for it, and when the camera cannot produce it the
capture session fails. There is no fallback, because an explicit size
stops the server from applying new video constraints and downsizing.

So `android webcam start` asks the phone what it supports and refuses a
size that is not on the list:

```bash
android webcam sizes
#   1920x1080
#   1280x720
#   640x480
#   frame rates: 7.5, 15.0, 30.0, 60.0

android webcam start --size 999x999
#   the phone does not support 999x999. Its cameras support:
#   1920x1080, 1280x720, 640x480
```

The frame rate is checked the same way, because the server asks the
camera for exactly that rate too. A camera that cannot do it may clamp
the request or fail the session, depending on the phone, so an
unsupported rate is refused before the stream starts:

```bash
android webcam start --fps 99
#   the phone does not report 99 fps. Its cameras report:
#   7.5, 15.0, 30.0, 60.0
```

Without those checks the stream starts and then dies, which looks like a
camera fault rather than a bad argument.

### The phone has to be awake

The phone's camera HAL releases the camera when the screen turns off, and
scrcpy's on-device server is a camera client like any other, so the
stream ends with the screen. Measured on this host: the stream ran
indefinitely while the screen was awake, and the buffer went black and
the process exited once it slept.

So `android webcam start` wakes the phone and tells it to stay awake
first. All of it is adb shell and none of it needs root:

```bash
$ android webcam start --background
[android] the phone is awake (Awake)
```

The wake has to be more than one key event. Measured on this device,
the key events that come out of the ambient display are not enough:

```
KEYCODE_WAKEUP alone   leaves the phone Dozing, which is the ambient
                       display.  The camera is released in Dozing, so
                       the frame goes black.
KEYCODE_MENU           wakes it all the way to Awake.
```

And `svc power stayon true` only holds while the screen is genuinely
on: on a phone that is not charging it keeps the screen on only if the
screen is already lit. Run as separate adb calls the phone can fall
back to Dozing in between, and the setting then has nothing to hold. So
the whole sequence runs as one shell command, in one order, followed by
`wm dismiss-keyguard`, because a locked screen produces a black frame
even while the device is awake.

Three things that were tried and do NOT work on this device, so do not
reach for them again:

| Tried | Why it fails |
|---|---|
| `settings put system screen_off_timeout 1800000` | Overridden by `mUserActivityTimeoutOverrideFromWindowManager=10000` on a window that sets `INPUT_FEATURE_DISABLE_USER_ACTIVITY` |
| `settings put global ambient_enabled 0` | The phone still falls to Asleep |
| `dumpsys deviceidle disable`, `cmd power set-mode 0`, an `adb shell sleep` session | All tried, the phone still falls to Asleep |

A stream that dies soon after it starts with no error in the log is
worth checking first: `adb shell dumpsys power | grep mWakefulness`
says `Asleep` when the screen is what stopped it. `android webcam
status` says `no-signal` when the process is alive but the camera has
been released, which is the state the wake sequence exists to prevent.

Two mechanisms now cover what the wake sequence alone cannot.  First,
`webcam start` pins `screen_off_timeout` to its maximum while the
stream runs (`hold_screen_awake()` / `release_screen_awake()` in
`android_camera.py`, state in `screen-awake.json`), because it is the
only stay-awake that holds on battery — `svc power stayon` and
`stay_on_while_plugged_in` both require charging, and scrcpy's own
`--stay-awake` has the same limit.  The pin is restored by `webcam
stop`, including through the service's `ExecStopPost`.  It is not
guaranteed everywhere: the table above records a window overriding the
timeout on this device, and where an override is present the pin loses.

Second, `webcam start` spawns `scripts/android-keep-awake`, a detached
loop that lives exactly as long as a `--v4l2-sink` stream exists.  Every
45 seconds it checks `mWakefulness`: a phone that is not `Awake` gets
the full wake sequence, an awake phone gets one `KEYCODE_MENU` — the
key modern launchers leave unbound — which resets the user-activity
timer so the screen timeout does not fire.  It is the fallback for the
case the pin cannot cover, and it exits on its own when the stream does.

### Which camera is free

The camera is not always the one that was asked for. Another app may hold
it, and the phone refuses the other side entirely:

```
Caused by: android.hardware.camera2.CameraAccessException: CAMERA_IN_USE (4):
connectHelper:1898: Higher-priority client using camera, ID "1"
currently unavailable
```

That names the camera and the client. On this host `com.crdroid.faceunlock`
held the front camera and the stream had to use the back one. Check who
holds what with:

```bash
adb shell dumpsys media.camera | grep -A8 "Active Camera Clients"
```

The phone's device ids in that dump match scrcpy's camera ids, so a
client holding device 0 is holding scrcpy's camera 0. That is what lets
the CLI check a camera before opening it, rather than only noticing the
refusal after the stream has already failed.

`android webcam start` therefore falls back to the other camera instead
of failing, and says so:

```bash
$ android webcam start --facing front --background
[android] the front camera was taken by another app on the phone, using the back camera instead
```

Pass `--no-fallback-camera` when the camera that was asked for is the
only acceptable one, and the start fails rather than quietly streaming
the wrong view.

### The settings file

The camera choices can be kept in a file, so a service that restarts the
stream comes back with the camera the user picked rather than the one
that was compiled in:

```bash
android webcam start --settings ~/.local/state/android-scrcpy-control/webcam-settings.json
```

The file is JSON, and every key is optional:

```json
{
  "facing": "front",
  "size": "1280x720",
  "fps": "30",
  "bitRate": "8M",
  "torch": false,
  "audio": false
}
```

The values in the file override the command line, because the file is
the more recent intent: it is what the GUI wrote last. The command line
still has to be valid, so a file with a bad value is refused the same
way a bad argument is.

### Proving it works

A running process is not proof. The proof is a frame:

```bash
android webcam status              # writer attached? picture arriving?
android webcam capture             # writes a real frame to a PNG
```

`android webcam status --json` reports two separate facts, because they
fail separately:

- `signal` — a writer is attached to the loopback. Read from the
  v4l2loopback sysfs `buffers` count, which is 0 with no writer and
  positive once one attaches. The old `v4l2-ctl --all | grep "Video
  input"` check only reflected this same fact indirectly and is no
  longer the check to use.
- `frame` — a frame read out of the device has actual content. The
  luma plane is measured and a flat fill (spread < 2.0) is reported as
  `blank: true` with `frame: false`. This is the check that catches a
  phone whose camera HAL released the camera while scrcpy kept running.

So `signal: true, frame: false` is the failure state: the process and
its writer are fine, and the picture is not there. `android webcam
status` exits nonzero in that state, so it can be used as a script
check. A by-hand read of the device still works:

```bash
v4l2-ctl -d /dev/video0 --stream-mmap --stream-count=1 \
  --stream-to=/tmp/frame.raw
# 0 bytes or a flat frame means no picture, regardless of the process
ffmpeg -f v4l2 -i /dev/video0 -frames:v 1 -y /tmp/frame.png
```

Do not use `ffmpeg` to read an idle device: with no writer it can block
and ignore SIGTERM. `v4l2-ctl --stream-count=1` returns immediately.

A capture with no stream running would return the frame the device is
holding and look exactly like a live one. `android webcam capture` refuses
in that case and tells you to start the stream first. Pass `--allow-stale`
if you really do want the stored frame:

```bash
android webcam capture                  # fails if no stream is running
android webcam capture --allow-stale    # reads the stored frame anyway
```

The stored frame is only there because `keep_format` is on. The driver
frees the buffers when the last writer closes the device, so without that
control the stale capture fails with `VIDIOC_STREAMON` returning an
input/output error.

### A frame can be valid and still be nothing

The last check is the one that catches the failure this phone actually
has. A black frame is a perfectly valid frame: the right size, the right
format, plenty of bytes. Every check that counts bytes says the camera
works. Only a measurement of the picture itself says there is nothing in
it.

So `android webcam capture --json` measures the frame it just read:

```bash
$ android webcam capture --json
{
  "ok": true,
  "bytes": 516137,
  "brightness": {
    "mean": 112.4,
    "min": 0,
    "max": 255,
    "range": 214,
    "saturation": 0.0,
    "black": false
  }
}
```

`mean` is the average brightness out of 255 and `range` is the spread
between the darkest and the brightest pixel. A frame is called black
when `mean < 30 AND range < 40`, and both halves are needed: a frame of
one colour, however bright, has a range of zero and is not a picture
either.

Measured on this device, the two states look like this:

| Frame | mean | range | black |
|---|---|---|---|
| Front camera, awake | 112.4 | 214 | no |
| Back camera, phone asleep | 17.7 | 15 | yes |
| Any camera, phone asleep | 17.3 | 3 | yes |

The mean check alone is not enough. A solid white frame has a mean of
255 and a range of 0, which is not black and is not a picture.

### Checking the host side without the phone

The host half of the path can be checked on its own, which is worth
doing because it is where the failures live. A stand-in for scrcpy that
writes a test pattern into the same device proves the whole chain:

```bash
#!/usr/bin/env bash
# a mock scrcpy that fills the loopback device
for arg in "$@"; do
  case "$arg" in
    --v4l2-sink=*) SINK="${arg#--v4l2-sink=}" ;;
    --camera-size=*) SIZE="${arg#--camera-size=}" ;;
  esac
done
ffmpeg -hide_banner -loglevel error \
  -f lavfi -i "testsrc=size=${SIZE}:rate=10" \
  -pix_fmt yuv420p -f v4l2 "$SINK"
```

With that on the PATH as `scrcpy`, the whole lifecycle can be run:

```bash
android webcam start --serial X:1 --background
android webcam status        # reports streaming and a signal, exits 0
android webcam capture       # writes a real frame
android webcam stop          # frees the device
```

### Proving it with the real phone

The host side can be proved without the phone. The phone side cannot,
because the frames come from the phone's camera. When the phone is
reachable, the whole live path is one command:

```bash
scripts/android-watch-phone
```

It connects, lists the cameras, starts the stream, checks that a
signal is arriving, captures a frame and stops again. The frame is
written to `~/.local/state/android-scrcpy-control/phone-proof.png` and
the outcome to `~/.local/state/android-scrcpy-control/phone-watch.result`,
so the proof is a file that can be looked at rather than a claim in a
log. The old frame and the old result are cleared first, so a stale
one cannot be mistaken for a new one.

It is meant to run under a systemd user unit so it survives the shell
that started it:

```bash
systemctl --user enable --now android-scrcpy-watch-phone.service
```

The last step matters more than it looks. Stopping the stream has to
free the device, and a stream whose children still hold it open leaves
it busy, so the next start fails with "Device or resource busy".

### Keeping the webcam up as a service

The stream ends when the phone's screen sleeps, so a webcam the user
opens in a conferencing app and expects to still be there needs
something to start it again. A systemd user unit does that:

```ini
# ~/.config/systemd/user/android-webcam.service
[Unit]
Description=Android camera as a host webcam (/dev/video0)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=%h/.local/bin/android webcam start --facing front --size 1280x720
Restart=always
RestartSec=10
KillMode=control-group
TimeoutStopSec=20

[Install]
WantedBy=default.target
```

Two details matter here. The stream runs in the foreground rather than
with `--background`, because `--background` detaches a child and the unit
would exit as soon as the child was detached. And `KillMode=control-group`
is what makes a stopped stream let go of the device, so the next start is
not told it is busy.

The unit restarts the stream when it ends, and the skill's CLI wakes the
phone each time. On this host the durable phone watcher
(`android-scrcpy-watch-phone.service`) has to be stopped before the webcam
unit runs, because the watcher starts its own stream and the two fight
over the camera:

```bash
systemctl --user disable --now android-scrcpy-watch-phone.service
```

Two failure modes are handled in the shipped unit rather than left to the
operator. First, the phone's endpoint is re-resolved at start time:
`android webcam start` uses an authorized adb device when one exists and
otherwise runs discovery once (`webcam_serial()` in `android_cli.py`), so a
phone that took a new IP or randomized port is found instead of the stream
dying on a remembered `ip:port`. Second, absence is "waiting", not a
crash: `ExecStartPre=android-wait-device 300 5` polls `adb devices` for up
to five minutes before the stream is attempted, so a phone that is simply
away leaves the unit in `activating (start-pre)` and the start limit only
fires for genuine fast failures. `android-watch` backs its discovery off
exponentially (30s→240s) while the phone is away, and `adb_connect.py`
skips the ephemeral port sweep on hosts that do not answer ping.

One size constraint is worth knowing before picking a resolution. The
phone's H.264 encoder crops frames to a multiple of 16, so a requested
1920x1080 is delivered as 1920x1072 while the loopback device keeps
advertising 1920x1080. Readers that check the frame's byte count against
the advertised size — ffmpeg's v4l2 demuxer and anything built on it —
drop every frame and see no picture. Sizes whose dimensions are both
multiples of 16 (1280x720, 1920x1440, 3840x2160) arrive exactly as
advertised. When the phone's size list is known, `webcam start` snaps an
unaligned request to the nearest aligned size it really supports
(`nearest_aligned_size()` in `android_camera.py`) — a requested 1920x1080
becomes 1920x1440 on the test phone — so what the loopback advertises is
what arrives for every reader, not only the ones that tolerate the
mismatch. `webcam capture` reads through `v4l2-ctl` and derives the
real geometry from the byte count, so it works either way. The device's
negotiated size is sticky across restarts: `workable_size()` now moves
the device to the requested size whenever the phone can produce it,
rather than keeping whatever the last stream left behind.

