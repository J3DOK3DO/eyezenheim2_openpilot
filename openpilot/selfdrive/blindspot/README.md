# Side and rear USB cameras: plan

Status: stage 1 done (capture, recording, side view, status icon, USB card storage). Stages 2+ are this plan.

Recordings are video by default (BlindspotCamFormat 0: MJPEG .avi at 30 fps, written as 1-minute files while driving
and joined into one drive_<time>.avi per drive (stitch.py, in the background; 1-hour max per file) as soon as the car
is in park for 2 s, since many commas lose power when the car turns off. Recording pauses in park and starts a new
folder when you drive off. The driving screen shows "Saving video" / "Video saved" / "Card safe to pull"), the camera's JPEGs
stored as they are, the biggest of 1920x1080 (~9 GB/hour), 1280x720 (~4 GB/hour) and 640x480 (~1.3 GB/hour) the camera offers, play in VLC), or 2 JPEG frames a second for detector tests (format 1, ~200 MB/hour).
Sentry mode (BlindspotCamSentry): keeps recording in park and after the car turns off (the manager keeps blindspotd
running offroad), an hour per folder, each finished hour joined in the background; stops below 12.2 V car battery for
60 s (the comma itself shuts down at 11.8 V) or after 12 h (BlindspotSentryStopped, cleared on the next drive). Needs the comma and the hub powered with the car off.
They go to a USB card or flash drive on the hub when one is plugged in (FAT32 or ext4; the AGNOS kernel
has no exFAT), mounted at /data/media/0/blindspot_card, kept until the card is 90% full. Without one they go to
/data/media/0/blindspot (down to 15 GB free; the oldest drives go first). The card is unmounted when going offroad: pull it only when parked.

Several cameras (the 3-camera dashcam, next): each camera's 1-minute files carry its name (left_0000_152948.avi,
rear_..., right_...) and are joined into one file per camera (drive_152948_left.avi, _rear, _right) plus
drive_152948.json, which says when each camera started. On a PC, `python tools/blindspot/combine.py <rec folder>`
lines them up and puts them side by side in one MP4 (left | rear | right, or `--layout grid`; needs ffmpeg). That
re-encodes, so it isn't done on the comma. Single-camera folders join as before.

## Two or three cameras

With one camera plugged in, it records as always (`drive_<time>.avi`). With two or more, each records its own video
(`drive_<time>_left.avi`, `_right.avi`, `_rear.avi`), all in the same recording. Every camera records at 1080p if it can
With several cameras the sides and the rear record at 720p, and a front camera at 1080p. A front camera (say a
gimbal OBSBOT, the one the camera commands and "camera follows" turn) is set by hand:
`python -m openpilot.selfdrive.blindspot.cameras set front <port>` (`cameras list` shows the ports); its videos are
drive_<time>_front.avi. The left blinker shows the left camera full screen, and the right blinker the right one.
Flashing the high beams (pulling the stalk toward you) shows the rear camera full screen for 10 seconds; flash again to
close it sooner. A blinker takes over. (Read from the car's STALK_STATUS message, 0x374 byte 5 bit 5.)

Cameras of the same model look alike, so each one is known by the USB port it's plugged into. Tell them apart once,
with the car off and sentry mode off (so the recorder isn't using them):

```
cd /data/openpilot
python -m openpilot.selfdrive.blindspot.cameras list            # what's plugged in, and which is which
python -m openpilot.selfdrive.blindspot.cameras identify left   # cover the LEFT camera with your hand first
```

`identify` grabs a second of video from each camera, and the dark one is the covered one. With two cameras, the other
one becomes the right. Until then, they're named in port order, which may be the wrong way round. If you move a
camera to another port, run `identify` again. `cameras set right 3-1.3` sets one by its port, and `cameras clear`
forgets them all.

## Date, time and speed

Each joined drive also gets two small subtitle files next to its videos (selfdrive/blindspot/timestamps.py): the day,
date and time ticking each second in the lower left, and the speed (mph, from the car, logged once a second while the
car is on) big in the lower right. drive_<time>.ass is the styled one (drag it onto the video in VLC or mpv);
drive_<time>.srt is plain, for video editors to import as captions. drive_<time>_overlay.avi is the same on a green
screen for editors like Filmora: put it on the track above the cameras and turn on Chroma Key. It's one frame a second
(a few minutes of CPU per hour of driving, about 1 MB a minute), not a re-encode of the cameras. All of them are
uploaded with the videos.

## Moving the OBSBOT

A gimbal camera (OBSBOT) can be turned while recording: `python -m openpilot.selfdrive.blindspot.ptz left` (or right,
up, down, zoom_in, zoom_out, center). The recorder does it (it holds the camera), 15 degrees a step across, 10 up or
down; it points the camera straight ahead again whenever it reopens it. selfdrive/blindspot/ptz.py.
It can also turn on its own ("camera follows", BlindspotCamFollow): blinker, 45 degrees toward the side you signal and
back ahead 2 s after; steering, with the steering wheel (a third as far, at most 45 degrees, straight ahead when
nearly straight), like headlights that follow the steering.

## Microphone

With "dashcam mic" on (BlindspotMic, off by default), the cabin's sound is recorded from a separate USB microphone (not a
camera's own: taking a webcam's sound stopped its video) while the dashcam records, and saved as drive_<time>.wav next to the videos, lined up
with them (selfdrive/blindspot/audio.py; `arecord`, 16 kHz mono, ~2 MB a minute). It's uploaded with them. In
California, recording a conversation generally needs everyone's consent: tell passengers, or turn it off.

## Upload to Google Drive

Once set up, every drive's joined video (drive_*.avi, plus drive_*.json with several cameras; nothing else) is
copied to Google Drive (folder comma-dashcam/, one video per drive named for when it started, e.g. 2026-12-02_09-30-06.avi;
several cameras: each drive in its own folder, 2026-12-02_09-30-06/, with ..._left.avi, ..._rear.avi and ..._right.avi in it,
so one drive is one download). Recordings minutes apart (a stop in Park, a reboot: under 10 min
between them) are first joined into one video, so a trip with stops is one file after you park on Wi-Fi that isn't metered (a phone hotspot is metered: no uploading there). It stops when you drive off and
carries on next time; each drive is uploaded once (marked .uploaded). The files stay on the card. Progress:
/dev/shm/blindspot_upload.json. Off: the "dashcam upload" toggle (developer settings, or Upload to Google Drive in
sunnylink), on by default but it does nothing until rclone is set up.

Quick upload (small videos, small.py, on by default; "dashcam quick upload" toggle): every 5 minutes each camera's
last five 1-minute files also become one small 480x270, 15 fps H.264 .mp4 (like the comma's own qcamera, up to ~2 MB
a minute per camera), uploaded whenever the comma is online, a phone hotspot too, while you drive: comma-dashcam/
<drive>/small/2026-12-02_09-35-06_front.mp4. Google Drive plays these in the browser. They don't depend on the "dashcam upload" toggle: turn that off to keep
the full videos on the card (a free 15 GB Drive holds about one full drive, or ~40 hours of these). Made at low priority, not while
the comma is above 80 °C. Needs PyAV with libx264, installed once on the comma: `python -m pip install --target /data/blindspot/pylib av`. More, with checks and troubleshooting: SMALL_VIDEOS.md.

Set up once:
1. Make your own Google client ID (rclone's shared one is being retired in 2026; about 10 minutes), following
   https://rclone.org/drive/#making-your-own-client-id. At console.cloud.google.com: new project, enable the Google
   Drive API, OAuth consent screen (External), Data Access scope `https://www.googleapis.com/auth/drive.file`,
   Clients > Create client > Desktop app (copy the ID and secret), then Audience > **Publish app**. Left in Testing,
   the sign-in expires every week and uploads stop. If "Publish" is greyed out, add a home page and privacy link under
   Branding (your fork's GitHub URL works for a personal app). "Requires verification" can be ignored for drive.file.
2. On your PC, install rclone (https://rclone.org/install/; on Windows unzip it and run `rclone config` in that
   folder): new remote named `gdrive`, storage `drive`, paste your client ID and secret, scope `drive.file` (it only
   sees what it uploads), no advanced config, sign in with the browser (Advanced > Go to rclone on the unverified-app
   warning: it's your own app). `rclone config file` shows where rclone.conf is.
3. On the comma (ssh; there's no unzip, so Python unpacks it):
   ```
   mkdir -p /data/rclone && cd /data/rclone
   curl -LO https://downloads.rclone.org/rclone-current-linux-arm64.zip
   python3 -c "import zipfile; z = zipfile.ZipFile('rclone-current-linux-arm64.zip'); n = [x for x in z.namelist() if x.endswith('/rclone')][0]; open('rclone', 'wb').write(z.read(n))"
   chmod +x rclone && rm rclone-current-linux-arm64.zip
   ```
   Copy rclone.conf over with your comma ssh key, e.g. on Windows:
   `scp -i "%USERPROFILE%\.ssh\comma_ed25519" "%APPDATA%\rclone\rclone.conf" comma@<comma ip>:/data/rclone/rclone.conf`
   (put the IP itself, no < >), then `chmod 600 /data/rclone/rclone.conf` on the comma. It holds your Google sign-in:
   never put it in the openpilot folder or a commit.
4. Check it: `python -m openpilot.selfdrive.blindspot.upload --list`, then without `--list` to upload what's there now.
   Folders uploaded before the videos were named by date (rec_.../drive_....avi): `--flatten` once moves each video
   up into comma-dashcam/ under its date-and-time name and deletes the emptied folders.

## The one rule

**The cameras can only add caution. They never take it away and never vouch for anything.**

- A camera can delay a suggestion, hold back a lane change, or make braking earlier and gentler.
- A camera never says a lane is "clear", never starts a lane change, and never limits how hard openpilot may brake.
- A missing, stale or unsure camera result counts as **unknown**, and unknown changes nothing:
  openpilot behaves exactly as it does with no cameras.

The driver always checks the mirror and starts lane changes.

## Hardware

```
comma four (USB-C)
  └─ RSHTECH 7-port hub, powered (12V/3A: car splitter PD36W USB-C port -> USB-C to DC 12V cable)
       ├─ chestnut            (hub's USB 3 lane)
       ├─ USB speaker
       └─ small powered hub   (once there are 2+ cameras: a camera fault can't reset the chestnut's hub)
            ├─ left camera    (looking back along the side, like the mirror)
            ├─ right camera
            └─ rear camera    (inside the rear window, looking back)
```

- Sonix 0c45:636b UVC webcams, MJPEG 1920x1080, else 1280x720, else 640x480. AGNOS has no uvcvideo, so they're read over libusb
  (`tools/blindspot/uvc_grab.py`, `selfdrive/blindspot/blindspotd.py`).
- Unpowered, the camera reset when streaming started and when the car started: power the hub.
- The 12V socket should switch off with the car (check the splitter's display goes dark after parking).

## Detection

One small off-the-shelf car detector (YOLOv8-nano class, 320 px input) shared by all cameras, in one
process. Tested on the first recordings: found parked and passing cars behind/beside; your own car's
flank must be masked (the strip on the car-side edge of each camera).

### When each camera is checked

| Camera | Recording | Detection runs when | Rate |
|---|---|---|---|
| Rear | always onroad | above ~15-20 mph | ~2/s |
| Left / right | always onroad | that blinker is on | ~8/s |
| Left / right | | a navigation exit on that side is within 3/4 mile | ~4/s (8/s once signaled) |
| Left | | once, just before a "pass the slow car" suggestion | single check |
| All | | parked / reversing | off |

Scheduler rules:
- **CPU budget** about half a core averaged over ~2 s; over budget, slow down rear first, then the
  side not being signaled toward. The signaled side is cut last.
- **Back off** (halve rates) when deviceState shows thermal status yellow or worse, or high CPU.
- Low priority (nice), never on the cores openpilot isolates (6-7).
- Always the newest frame per camera (shared memory, no queue); skip frames rather than lag.
- Every result is timestamped; older than ~0.5 s when needed = unknown.
- Later, if the CPU budget is too tight: run the detector on the comma's own GPU (mostly idle while
  the chestnut runs the driving model).

Estimated cost: video capture + recording + side view for three cameras ~3% of total CPU;
detection mostly the rear camera at 2/s (~0.2-0.4 core) with short blinker bursts. Measure on device.

## Features

### 1. Blinker hold: "Hold on, car beside you"
You signal toward a side where the camera sees a car next to you: spoken warning, caption, and the
lane change is held (sunnypilot lane change). Unknown camera result: no hold.

### 2. Navigation exit heads-up (3/4 mile)
When navigation is on and the next maneuver is an exit (`off ramp`, or a highway `fork`) on a side:
- at 3/4 mile (1,207 m): *"Exit in three-quarters of a mile. Signal right when it's safe."*
  caption "Exit ahead · Signal right"
- it waits while that side's camera sees a car beside you; if one is still there by ~1/4 mile it
  speaks anyway and adds *"Car beside you"*
- once per exit; silent if you've already signaled toward it; never says "clear"
- precedes the navigation panel's own exit instruction, which is unchanged
- no camera on that side, or camera offline: the heads-up still comes, from navigation alone
- ordinary street turns don't count (exits and highway forks only)

### 3. Slow-car passing suggestion (left camera)
Stuck behind a slower lead well under the set speed for a while: one left-camera check, then
*"Slow car ahead. Pass on the left when it's safe."*; waits while a car is beside you on the left.

### 4. Tailgater caution (rear camera)
A car close behind (under ~1 s gap at your speed, distance from its apparent width, ~1.8 m) for
several seconds turns on a tailgater flag, cleared a few seconds after the gap opens. While on:
- stop-line assist starts braking earlier and more gradually (like wet roads mode)
- a little more room to the car ahead
- hard braking stays fully available: a needed hard stop still happens

## Order of work

1. Powered hub; one 10-minute recording drive with cars passing on the left (blindspotd records).
2. Score the detector on that footage: own-car mask, "beside you" zone, thresholds.
3. Detector process with the scheduler above; publish per-side results with timestamps.
4. Blinker hold (1), then the navigation exit heads-up (2): new narrator clips for all voices.
5. Rear camera at the rear window, a recording drive with a close follower, then tailgater caution (4).
6. Second side camera and the camera sub-hub; passing suggestion (3); measure CPU and temperature.
