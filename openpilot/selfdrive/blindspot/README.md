# Side and rear USB cameras: plan

Status: stage 1 done (capture, recording, side view, status icon, USB card storage). Stages 2+ are this plan.

Recordings are video by default (BlindspotCamFormat 0: MJPEG .avi at 10 fps, written as 1-minute files while driving
and joined into one drive_<time>.avi per drive (stitch.py, in the background; 1-hour max per file) as soon as the car
is in park for 2 s, since many commas lose power when the car turns off. Recording pauses in park and starts a new
folder when you drive off. The driving screen shows "Saving video" / "Video saved" / "Card safe to pull"), the camera's JPEGs
stored as they are, ~450 MB/hour, play in VLC), or 2 JPEG frames a second for detector tests (format 1, ~200 MB/hour).
Sentry mode (BlindspotCamSentry): keeps recording in park and after the car turns off (the manager keeps blindspotd
running offroad), an hour per folder, each finished hour joined in the background; stops below 12.2 V car battery for
60 s (the comma itself shuts down at 11.8 V) or after 12 h (BlindspotSentryStopped, cleared on the next drive). Needs the comma and the hub powered with the car off.
They go to a USB card or flash drive on the hub when one is plugged in (FAT32 or ext4; the AGNOS kernel
has no exFAT), mounted at /data/media/0/blindspot_card, kept until the card is 90% full. Without one they go to
/data/media/0/blindspot (2 GB cap). The card is unmounted when going offroad: pull it only when parked.

Several cameras (the 3-camera dashcam, next): each camera's 1-minute files carry its name (left_0000_152948.avi,
rear_..., right_...) and are joined into one file per camera (drive_152948_left.avi, _rear, _right) plus
drive_152948.json, which says when each camera started. On a PC, `python tools/blindspot/combine.py <rec folder>`
lines them up and puts them side by side in one MP4 (left | rear | right, or `--layout grid`; needs ffmpeg). That
re-encodes, so it isn't done on the comma. Single-camera folders join as before.

## Upload to Google Drive

Once set up, every joined drive is copied to Google Drive (folder comma-dashcam/, one folder per drive) after you
park on Wi-Fi that isn't metered (a phone hotspot is metered: no uploading there). It stops when you drive off and
carries on next time; each drive is uploaded once (marked .uploaded). The files stay on the card. Progress:
/dev/shm/blindspot_upload.json. Off: delete /data/rclone/rclone.conf, or `touch /data/rclone/off`.

Set up once:
1. On your PC, install rclone (https://rclone.org/install/) and run `rclone config`: new remote, name `gdrive`,
   storage `drive`, leave client id/secret empty, scope `drive.file` (it can only see what it uploads), sign in in
   the browser it opens. Then `rclone config file` shows where it saved rclone.conf.
2. On the comma (ssh):
   ```
   mkdir -p /data/rclone && cd /data/rclone
   curl -LO https://downloads.rclone.org/rclone-current-linux-arm64.zip
   unzip -j rclone-current-linux-arm64.zip '*/rclone' && chmod +x rclone && rm rclone-current-linux-arm64.zip
   ```
3. Copy rclone.conf from the PC to the comma: `scp <path from step 1> comma@<comma ip>:/data/rclone/rclone.conf`
4. Check it: `python -m openpilot.selfdrive.blindspot.upload --list`, then without `--list` to upload what's there now.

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

- Sonix 0c45:636b UVC webcams, MJPEG 640x480. AGNOS has no uvcvideo, so they're read over libusb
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
- more room to the car ahead: built (selfdrive/controls/lib/tailgate_gap.py, toggle TailgateGap). The detector
  writes /dev/shm/blindspot_rear.json {"time": monotonic, "tailgater": bool}; the time gap grows up to +0.5 s at
  0.04 s/s (made by easing off, not braking), held 8 s after the tailgater leaves, then shrinks back
- hard braking stays fully available: a needed hard stop still happens

## Order of work

1. Powered hub; one 10-minute recording drive with cars passing on the left (blindspotd records).
2. Score the detector on that footage: own-car mask, "beside you" zone, thresholds.
3. Detector process with the scheduler above; publish per-side results with timestamps.
4. Blinker hold (1), then the navigation exit heads-up (2): new narrator clips for all voices.
5. Rear camera at the rear window, a recording drive with a close follower, then tailgater caution (4).
6. Second side camera and the camera sub-hub; passing suggestion (3); measure CPU and temperature.
