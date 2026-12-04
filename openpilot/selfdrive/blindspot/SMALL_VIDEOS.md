# Dashcam small videos: uploaded while you drive

Small, low-res copies of the dashcam video go up to Google Drive **while you drive**, whenever the comma has
internet, including the phone hotspot. The full HD videos stay on the card (and go up later, parked on home Wi-Fi, only if
"dashcam upload" is on).

## What happens

1. **Recording:** the cameras record full HD to the card in 1-minute pieces (front 1080p, sides 720p, MJPEG `.avi`).
2. **Every 5 minutes, while the comma has internet**, for each camera, the last five 1-minute pieces become one
   small video (no internet: nothing is made, so no CPU or heat goes into videos that couldn't go up anyway;
   minutes recorded offline get theirs once the internet is back, until the drive is joined at park):
   - 480x270 (4:3 cameras: 360x270), 15 fps, H.264 `.mp4`, like the comma's own qcamera
   - about 2 MB a minute per camera at most
   - only every other frame is read off the card, and the JPEGs are shrunk while they're decoded, to keep the CPU work low
3. **Upload:** every 30 seconds, if the comma is online (any Wi-Fi, hotspot included), anything not yet uploaded goes
   to Google Drive with rclone. Each file is marked `.up` once it's there, so it's only sent once. With no internet it
   just tries again later.
4. **When you park:** before the 1-minute pieces are joined into the full drive video (which deletes them), the
   drive's remaining pieces are made into small videos too, if the comma is online then. Parked offline, those
   minutes get no small videos (the HD video on the card still has them).

## Where they end up in Google Drive

```
comma-dashcam/
  2026-12-04_09-30-06/          <- one folder per drive (when it started)
    small/
      2026-12-04_09-30-06_front.mp4
      2026-12-04_09-30-06_right.mp4
      2026-12-04_09-35-06_front.mp4
      ...
```
Google Drive plays these right in the browser. It can't play the full MJPEG videos.

## Settings

| Setting | What it does | Default |
|---|---|---|
| **dashcam quick upload** (`BlindspotSmall`) | makes and uploads the small videos | on |
| **dashcam upload** (`BlindspotUpload`) | uploads the full HD videos when parked on home Wi-Fi | on (turn off to keep HD on the card only) |
| **BlindspotCam** | the camera feature itself; nothing runs without it | off |

The small videos have their own setting, so they still upload with the HD upload off.

## Data and storage

- Hotspot data: up to ~2 MB/min per camera, so up to ~240 MB/hour with two cameras (~350 MB with three).
  Grainy night video is near the top of that range.
- The free 15 GB Drive holds about 40 hours of small videos. Old ones aren't deleted automatically (yet).

## Heat and CPU

- Runs at low priority on one core, so driving always comes first.
- Pauses making new small videos while the comma is above **80 °C** (the last piece of a drive is still made).
- Temperature badge (top right, °C): white under 75, orange from 75, red from 85.
- The comma's hardware video encoder isn't reachable from PyAV on this kernel, so it encodes on the CPU (libx264).
  If it ever runs hot, the small videos can drop to 10 fps.

## The parts

| File | Job |
|---|---|
| `selfdrive/blindspot/small.py` | finds ready 5-minute pieces, encodes them, uploads them |
| `selfdrive/blindspot/smalld.py` | the background service (every 30 s): make, then upload if online |
| `selfdrive/blindspot/stitch.py` | makes a drive's last small piece before joining |
| `selfdrive/blindspot/trips.py` | moves small videos along when recordings minutes apart are joined into one trip |
| `system/manager/process_config.py` | starts `blindspot_smalld` when BlindspotCam and BlindspotSmall are on |
| `selfdrive/blindspot/restart.py` | stops the camera setting staying off after a power cut mid-restart |

## Setting it up (someone new to this fork)

Everything below is per comma: nothing of anyone else's (Google sign-in, Drive) is in the fork, so your videos go to
**your own** Google Drive.

1. **Cameras on.** Turn on the USB camera setting (`BlindspotCam`, off by default; developer settings or sunnylink)
   and tell the cameras apart once, as in README.md, "Two or three cameras":
   ```
   cd /data/openpilot
   python -m openpilot.selfdrive.blindspot.cameras list
   python -m openpilot.selfdrive.blindspot.cameras identify left        # cover the LEFT camera first
   python -m openpilot.selfdrive.blindspot.cameras set front <port>     # a front camera, if you have one
   ```
2. **rclone and your Google sign-in** in `/data/rclone/` (`rclone` and `rclone.conf`, remote named `gdrive`):
   follow README.md, "Upload to Google Drive" (your own Google client ID, sign in on your PC, copy both over).
3. **The video encoder (PyAV)**, which openpilot's Python doesn't have:
   ```
   python -m pip install --target /data/blindspot/pylib av
   ```
   It's in `/data`, so it survives comma updates but not a factory reset.
4. **Small videos only?** "dashcam upload" (`BlindspotUpload`, the full HD videos) is **on** by default, so the HD
   drives also go up when you park on home Wi-Fi. To keep HD on the card only (a free 15 GB Drive holds about one
   full drive), turn it off:
   ```
   python -c "from openpilot.common.params import Params; Params().put_bool('BlindspotUpload', False)"
   ```
5. **Reboot.** "dashcam quick upload" (`BlindspotSmall`) is on by default: the small videos start on your next drive
   with internet. Check with the commands below.

## Checking it (on the comma, ssh)

```
pgrep -af smalld                                   # the service is running
cat /data/params/d/BlindspotSmall; echo            # 1
cat /data/params/d/BlindspotCam; echo              # 1
PYTHONPATH=/data/blindspot/pylib python -c "import av; print('libx264' in av.codecs_available)"   # True
/data/rclone/rclone about gdrive: --config /data/rclone/rclone.conf   # the right Google account
ls /data/media/0/blindspot_card/blindspot/*/small/ 2>/dev/null        # small videos made (card)
```

## If nothing shows up

- **No `smalld`:** check `BlindspotCam` is 1. The camera setting used to switch itself off after a power cut;
  that's fixed now, but turn it back on with
  `python -c "from openpilot.common.params import Params; Params().put_bool('BlindspotCam', True)"`.
- **Encoder check says `No module named 'av'`:** run the pip line above again.
- **Small videos made but not in Drive:** no internet, or the rclone sign-in expired. Check the `rclone about` line.
- **Old drives:** only drives recorded since the update get small videos. Drives already joined into one big
  video don't.

## Switching Google accounts

On the PC, in the rclone folder (PowerShell needs the `.\`):
```
.\rclone config reconnect gdrive:
```
Sign in with the other email, then copy `%APPDATA%\rclone\rclone.conf` to `/data/rclone/rclone.conf` on the comma
(MobaXterm's SFTP panel or scp) and `chmod 600` it.
