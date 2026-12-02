#!/usr/bin/env python3
"""USB blind-spot camera test, run by the manager while onroad when the BlindspotCam toggle is on.

- streams MJPEG from the USB webcam (UVC over libusb, see tools/blindspot/uvc_grab.py: AGNOS has no uvcvideo)
- with BlindspotCamRecord on, records to rec_<count>--<time>/ folders (storage.py): as video (BlindspotCamFormat 0: 1-minute MJPEG .avi
  files at 30 fps, the camera's JPEGs stored as they are, so almost no CPU), or as 2 JPEG frames a second for offline
  detector tests (BlindspotCamFormat 1). On a USB
  card or flash drive on the hub if there is one (FAT32 or ext4, see storage.py), else /data/media/0/blindspot,
  deleting the oldest recordings to stay under the cap (card: 90% full, internal: 2 GB)
- with BlindspotCamView on, writes a mirrored preview (320x240 RGBA) to /dev/shm for the driving screen
- publishes its state for the screen's camera icon (/dev/shm/blindspot_status.json)

It only reads from the camera and never feeds anything that drives the car.
"""
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from io import BytesIO
from pathlib import Path

from openpilot.cereal import log
from opendbc.car.structs import car
from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.common.time_helpers import system_time_valid
from openpilot.selfdrive.blindspot import storage
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter
from openpilot.selfdrive.blindspot import stitch
from openpilot.selfdrive.blindspot import upload
from openpilot.tools.blindspot.uvc_grab import (DEFAULT_VID_PID, Camera, FrameAssembler, ensure_dht, find_uvc_camera, packet_cap,
                                                write_status)

CARD_CHECK_EVERY = 5.0  # s between looks for a USB card while recording to /data
PREVIEW_PATH = '/dev/shm/blindspot_preview.rgba'
ACTIVE_S = 10.0  # joining skips a folder with a file written this recently: a recording still going (30 fps = 0.03 s)
PREVIEW_HEADER = struct.Struct('<HHI')  # width, height, frame counter; then width*height*4 bytes RGBA
PREVIEW_SIZE = (320, 240)  # big enough to fill the driving screen on the blinker (at 16:9: 320x180)
# the biggest the camera offers of these: 1080p for the dashcam (plates, signs), else 720p, else 480p
SIZES, FPS = ((1920, 1080), (1280, 720), (640, 480)), 30  # 30 fps: smooth like normal video (10 looked choppy)
RECORD_FPS = 2.0  # frames mode
VIDEO_SEGMENT = 60.0  # s per .avi file: a power cut loses at most the end of one file's index
VIDEO, FRAMES = 0, 1  # BlindspotCamFormat
VIDEO_SYNC_EVERY = 2.0  # s: video is forced onto the storage this often, so a power cut loses at most ~2 s
                        # (Linux otherwise holds new data in memory for up to ~30 s). ~260 kB per sync.
PREVIEW_FPS = 8.0
STATUS_EVERY = 0.5
PARAMS_EVERY = 2.0
PARK_SAVE_AFTER = 2.0  # s in park before the drive's video is saved: many commas lose power when the car turns off,
                       # so saving after offroad would never happen for them
REOPEN_BACKOFF_MAX = 30.0  # s: a camera that keeps dropping (not enough power) is retried less and less often,
                           # since every reconnect costs the USB bus and the CPU something
SENTRY_MIN_VOLTAGE = 12.2  # V: sentry mode stops below this for SENTRY_LOW_S. Was 11.9, just above the comma's own
                           # low-battery shutdown (11.8 V, power_monitoring.py): it ran the Accord Hybrid's 12 V battery
                           # down to 11.8 V, near empty, and a hybrid with a flat 12 V battery won't go READY. 12.2 V
                           # keeps about half the charge. A resting battery with the comma and hub on reads ~12.0 V, so
                           # sentry now runs mainly while the battery is well charged (after a drive), not for hours.
SENTRY_LOW_S = 60.0
SENTRY_RECOVER_V = 0.05  # V above the cutoff the smoothed voltage must climb before a low-battery timer resets
SENTRY_VOLTAGE_TAU = 30.0  # s: the battery reading bounces ~0.15 V with the load; the cutoff goes by this smoothed value
SENTRY_MAX_S = 12 * 3600  # sentry mode stops after this long with the car off
SENTRY_FOLDER_S = 3600  # with the car off, a new recording folder (and file) every hour, the last one joined in the background
NO_FRAME_REOPEN = 3.0  # s without a frame from an open camera: treat it as gone and reopen it


def find_usb_node(vid: int, pid: int, sys_usb: Path = Path('/sys/bus/usb/devices')) -> str | None:
  """/dev/bus/usb/BBB/DDD of the first device with this vendor/product id (sysfs, no libusb needed)."""
  try:
    for d in sorted(sys_usb.iterdir()):
      try:
        if int((d / 'idVendor').read_text(), 16) == vid and int((d / 'idProduct').read_text(), 16) == pid:
          return f"/dev/bus/usb/{int((d / 'busnum').read_text()):03d}/{int((d / 'devnum').read_text()):03d}"
      except (OSError, ValueError):
        continue
  except OSError:
    pass
  return None


def reopen_delay(streak: int) -> float:
  """Wait before reopening after `streak` failed or short-lived sessions in a row: 0.5, 1, 2, 4 ... 30 s."""
  return 0.0 if streak <= 0 else min(REOPEN_BACKOFF_MAX, 0.5 * 2 ** (streak - 1))


def open_camera_node(vid: int, pid: int) -> bool:
  """Make the camera's usbfs node readable by this (non-root) process. It's a new node after every reconnect."""
  node = find_usb_node(vid, pid)
  if node is None:
    return False
  if not os.access(node, os.R_OK | os.W_OK):
    subprocess.run(['sudo', '-n', 'chmod', '666', node], check=False, timeout=5, capture_output=True)
  return os.access(node, os.R_OK | os.W_OK)


def preview_size(cam_size: tuple[int, int] | None) -> tuple[int, int]:
  """PREVIEW_SIZE's width, the camera's shape: 320x240 for 480p, 320x180 for 720p (the screen reads the size)."""
  if not cam_size:
    return PREVIEW_SIZE
  return PREVIEW_SIZE[0], round(PREVIEW_SIZE[0] * cam_size[1] / cam_size[0])


def preview_rgba(jpeg: bytes, size: tuple[int, int] = PREVIEW_SIZE) -> bytes | None:
  """Mirrored RGBA preview. JPEG draft mode decodes straight at 1/2 scale, so this is a few ms."""
  from PIL import Image, ImageOps
  try:
    im = Image.open(BytesIO(jpeg))
    im.draft('RGB', size)
    im = ImageOps.mirror(im.convert('RGB').resize(size)).convert('RGBA')  # mirrored, like looking in the side mirror
    return im.tobytes()
  except Exception:
    return None


def write_preview(rgba: bytes, counter: int, size: tuple[int, int] = PREVIEW_SIZE, path: str = PREVIEW_PATH) -> None:
  tmp = f"{path}.tmp"
  try:
    with open(tmp, 'wb') as f:
      f.write(PREVIEW_HEADER.pack(size[0], size[1], counter) + rgba)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
  except OSError:
    pass


def on_home_wifi(sm) -> bool:
  """Wi-Fi that isn't metered (a phone hotspot is): where uploading the dashcam video is fine."""
  try:
    ds = sm['deviceState']
    return bool(sm.seen['deviceState'] and ds.networkType == log.DeviceState.NetworkType.wifi and not ds.networkMetered)
  except (AttributeError, KeyError):
    return False


def stop_upload(proc: subprocess.Popen | None) -> None:
  """The car is driving off: stop an upload (ours, or one left running from the last drive). Joining isn't stopped."""
  pids = set()
  if proc is not None and proc.poll() is None:
    pids.add(proc.pid)
  try:
    pids.add(int(Path(stitch.RUNNING_PATH).read_text()))
  except (OSError, ValueError):
    pass
  for pid in pids:
    try:
      os.kill(pid, signal.SIGTERM)
    except OSError:
      pass


def start_stitch(out_dir: Path, unmount: bool, upto: Path | None, upload: bool = False) -> subprocess.Popen | None:
  """Join finished recordings' 1-minute videos into one file each, in the background (and unmount the card after).
  `upto`: the recording just finished, joined even though it was just written. Any other folder still being written
  (one starting now) is left alone. Not by folder name: after a reboot the clock can be months off for a while, so
  a December drive can sort after a new rec_20261012_... folder and was skipped."""
  cmd = [sys.executable, '-m', 'openpilot.selfdrive.blindspot.stitch', str(out_dir), '--skip-active', str(ACTIVE_S)]
  cmd += (['--finished', upto.name] if upto is not None else []) + (['--unmount'] if unmount else [])
  cmd += ['--upload'] if upload else []
  try:
    return subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
  except OSError as e:
    cloudlog.warning(f"blindspotd: couldn't start joining the videos: {e}")
    return None


def car_voltage(sm) -> float | None:
  """The car's 12 V battery, as the panda measures it (V)."""
  try:
    if sm.seen['pandaStates'] and len(sm['pandaStates']):
      return sm['pandaStates'][0].voltage / 1000.0
  except (AttributeError, IndexError):
    pass
  return None


class VoltageFilter:
  """Smoothed car battery voltage: a single reading above the cutoff no longer restarts the low-battery timer."""
  def __init__(self, tau: float = SENTRY_VOLTAGE_TAU):
    self.tau = tau
    self.v: float | None = None
    self.t: float | None = None

  def update(self, volts: float, now: float) -> float:
    if self.v is None or self.t is None:
      self.v = volts
    else:
      a = min(1.0, max(0.0, now - self.t) / self.tau)
      self.v += a * (volts - self.v)
    self.t = now
    return self.v


def update_low_since(low_since: float | None, smooth: float, now: float) -> float | None:
  """When the smoothed voltage went below the cutoff; it has to recover by SENTRY_RECOVER_V to count as back up."""
  if smooth < SENTRY_MIN_VOLTAGE:
    return low_since if low_since is not None else now
  if low_since is not None and smooth < SENTRY_MIN_VOLTAGE + SENTRY_RECOVER_V:
    return low_since
  return None


def sentry_stop_reason(sm, now: float, off_since: float, low_since: float | None) -> str | None:
  if low_since is not None and now - low_since >= SENTRY_LOW_S:
    return f"car battery below {SENTRY_MIN_VOLTAGE:.1f} V"
  if now - off_since >= SENTRY_MAX_S:
    return f"{SENTRY_MAX_S / 3600:.0f} hours with the car off"
  return None


def card_busy(proc: subprocess.Popen | None) -> bool:
  """A join (ours or one left from the last drive) still has the card: don't start recording to it."""
  return (proc is not None and proc.poll() is None) or stitch.stitch_running()


def main():
  import usb1

  params = Params()
  vid, pid = DEFAULT_VID_PID
  ctx = usb1.USBContext()
  # USB events (the camera's frames) are handled on their own thread, so writing files, saving and the preview never
  # keep the camera waiting: a stall longer than the queued transfers breaks the stream.
  usb_stop = threading.Event()
  usb_error = threading.Event()

  def usb_events():
    while not usb_stop.is_set():
      try:
        ctx.handleEventsTimeout(tv=0.05)
      except usb1.USBError:
        usb_error.set()
        time.sleep(0.05)
  usb_thread = threading.Thread(target=usb_events, name='blindspot_usb', daemon=True)
  usb_thread.start()
  asm = FrameAssembler()
  cam = None
  record = params.get_bool("BlindspotCamRecord")
  view = int(params.get("BlindspotCamView", return_default=True) or 0)
  fmt = int(params.get("BlindspotCamFormat", return_default=True) or 0)
  rec_dir: Path | None = None
  video: MjpegAviWriter | None = None
  video_seg, next_video, video_frame, video_end = 0, 0.0, b'', 0.0
  recorded_s = 0.0  # seconds of video written
  next_sync = 0.0
  out_dir, on_card = storage.INTERNAL_DIR, False
  next_card_check = 0.0
  total, last_frame_t, seen, recorded, previews, reconnects = 0, None, 0, 0, 0, 0
  cam_opened_t = 0.0
  fail_streak, next_open = 0, 0.0  # reconnect back-off
  sm = messaging.SubMaster(['carState', 'deviceState', 'pandaStates'])
  sentry = params.get_bool("BlindspotCamSentry")
  off_since: float | None = None  # car turned off with sentry mode on
  low_since: float | None = None
  volt_filter = VoltageFilter()
  sentry_rearmed = False  # BlindspotSentryStopped cleared for this drive
  rec_started = 0.0
  size: tuple[int, int] | None = None  # what the camera streams (1080p, else 720p, else 480p)
  park_since: float | None = None
  paused = False  # in park and this drive's video saved: wait for the next drive
  unsaved = False  # something recorded since the last save
  stitch_proc: subprocess.Popen | None = None
  # The manager stops us with SIGINT when going offroad. Python raises KeyboardInterrupt wherever the main thread is,
  # and most of the time that's inside a libusb transfer callback, where ctypes prints and swallows it: we'd keep
  # running until the manager SIGKILLs us, without closing the video or writing "done". A flag is checked instead.
  stop = []
  def on_stop(signum, frame):
    stop.append(signum)
  signal.signal(signal.SIGINT, on_stop)
  signal.signal(signal.SIGTERM, on_stop)
  next_status = next_rec = next_preview = next_params = 0.0
  t0 = time.monotonic()
  outcome = 'failed'
  cloudlog.info("blindspotd: started")

  write_status('recording', 0, None, 0)
  try:
    while not stop:
      now = time.monotonic()
      if now >= next_params:
        record = params.get_bool("BlindspotCamRecord")
        view = int(params.get("BlindspotCamView", return_default=True) or 0)
        sentry = params.get_bool("BlindspotCamSentry")
        new_fmt = int(params.get("BlindspotCamFormat", return_default=True) or 0)
        if new_fmt != fmt:
          fmt, rec_dir = new_fmt, None  # a format change starts a new recording
          if video is not None:
            video.close()
            video = None
        next_params = now + PARAMS_EVERY
        if rec_dir is not None and storage.is_unsynced(rec_dir) and system_time_valid():
          old_name = rec_dir.name  # the clock is set now: name the recording for when it really started
          rec_dir = storage.dated_recording(rec_dir, time.time() - (now - rec_started))
          cloudlog.info(f"blindspotd: clock set, {old_name} -> {rec_dir.name}")
      sm.update(0)
      car_on = not sm.seen['deviceState'] or sm['deviceState'].started
      # sentry mode keeps recording in park: nothing to save until it stops
      in_park = sm.seen['carState'] and sm['carState'].gearShifter == car.CarState.GearShifter.park and not sentry
      park_since = (park_since or now) if in_park else None
      if sentry and not car_on:
        off_since = off_since or now
        stop_why = sentry_stop_reason(sm, now, off_since, low_since)
        volts = car_voltage(sm)
        if volts is not None and sm.updated['pandaStates']:
          smooth = volt_filter.update(volts, now)
          low_since = update_low_since(low_since, smooth, now)
        if stop_why:
          cloudlog.warning(f"blindspotd: sentry mode stopped: {stop_why}")
          params.put_bool("BlindspotSentryStopped", True)  # the manager stops us; the next time the car is on clears it
          break
        if video is not None and rec_dir is not None and now - rec_started > SENTRY_FOLDER_S:
          video.close()  # an hour of sentry video: start a new one, join this one now in case power goes
          stitch_proc = start_stitch(out_dir, False, rec_dir)
          video, rec_dir = None, None
      else:
        off_since, low_since = None, None
        # the car is on (charging the 12 V battery): sentry mode may run again after it turns off. Nothing used to
        # clear this, so one low-battery stop turned sentry mode off for good.
        if not sentry_rearmed and sm.seen['deviceState'] and sm['deviceState'].started:
          sentry_rearmed = True
          if params.get_bool("BlindspotSentryStopped"):
            params.put_bool("BlindspotSentryStopped", False)
            cloudlog.info("blindspotd: car on, sentry mode ready again for when it turns off")
      if paused and not in_park:
        paused = False  # driving again: the next frame starts a new recording
        if card_busy(stitch_proc):
          stop_upload(stitch_proc)  # an upload must not share the hub (or a hotspot) with driving
        cloudlog.info("blindspotd: out of park, recording again")
      elif not paused and park_since is not None and now - park_since >= PARK_SAVE_AFTER and record:
        paused = True
        if video is not None:
          try:
            video.close()
          except OSError:
            pass
          video = None
        finished, rec_dir = rec_dir, None
        if unsaved and fmt == VIDEO:
          # joins, uploads (parked on home Wi-Fi, if set up), then unmounts the card
          stitch_proc = start_stitch(out_dir, on_card, finished, upload=on_home_wifi(sm) and upload.enabled() and upload.configured())
          if stitch_proc is None and on_card:
            storage.unmount_card()
        elif on_card:
          storage.unmount_card()
          stitch.write_status('saved', 0, 0, True, card_removable=not storage.is_mounted())
        out_dir, on_card, unsaved = storage.INTERNAL_DIR, False, False
        cloudlog.info("blindspotd: parked, saving the video")
      if record and not paused and not on_card and now >= next_card_check and not card_busy(stitch_proc):
        next_card_check = now + CARD_CHECK_EVERY
        if (card := storage.mount_card()) is not None:
          out_dir, on_card, rec_dir = card, True, None  # the next frame starts a new recording on the card
          if video is not None:
            video.close()
            video = None
          cloudlog.info(f"blindspotd: recording to the USB card ({card})")
        elif storage.usb_disks():
          next_card_check = now + 60.0  # a card is there but won't mount (exFAT/NTFS?): don't hammer it
          cloudlog.warning("blindspotd: USB card found but it won't mount, format it FAT32 or ext4")
      if now >= next_status:
        write_status('parked' if paused else 'reconnecting' if cam is None else 'recording', total,
                     None if last_frame_t is None else now - last_frame_t, reconnects, storage='card' if on_card else 'internal',
                     sentry=sentry and not car_on)
        next_status = now + STATUS_EVERY

      if cam is None:
        if now < next_open:
          time.sleep(0.1)
          continue
        try:
          found = find_uvc_camera()  # whichever webcam is plugged in (the old Sonix, an OBSBOT, ...)
          if found is not None and found != (vid, pid):
            cloudlog.info(f"blindspotd: camera {found[0]:04x}:{found[1]:04x}")
            vid, pid = found
          if not open_camera_node(vid, pid):
            raise LookupError("camera not on the bus")
          # sessions dying right away: every other try stays on single-transaction USB packets (some cameras can't
          # stream the bigger ones they ask for)
          cam = Camera(usb1, ctx, vid, pid, SIZES, FPS, asm, verbose=False, max_packet=packet_cap(fail_streak))
          cam.start()
          if cam.size != size:
            if video is not None:  # another size mid-drive (a different camera plugged in): a new recording
              try:
                video.close()
              except OSError:
                pass
              video, rec_dir = None, None
            if size is not None or cam.size != SIZES[0]:
              cloudlog.info(f"blindspotd: recording at {cam.size[0]}x{cam.size[1]}")
            size = cam.size
          cam_opened_t = now
          if last_frame_t is not None:
            reconnects += 1
          if fail_streak <= 3 or fail_streak % 10 == 0:
            cloudlog.info(f"blindspotd: camera streaming ({reconnects} reconnects)")
        except Exception as e:  # anything from a camera half on the bus: retry, never crash the recorder
          cam = None
          fail_streak += 1
          if fail_streak <= 3 or fail_streak % 10 == 0:
            cloudlog.warning(f"blindspotd: camera not available ({fail_streak} in a row): {e!r}")
          next_open = now + reopen_delay(fail_streak)
          cloudlog.debug(f"blindspotd: camera not available: {e!r}")
          continue
      time.sleep(0.008)  # frames arrive on the USB thread: every 33 ms at 30 fps, so look often enough not to skip one
      if usb_error.is_set():
        usb_error.clear()
        cam.failed = True
      if not cam.failed and now - max(cam_opened_t, last_frame_t or 0.0) > NO_FRAME_REOPEN:
        # the camera can drop off and come back without libusb telling the open transfers (they just stop):
        # no frames for a few seconds means reopen it
        cloudlog.warning(f"blindspotd: no frames for {NO_FRAME_REOPEN:.0f} s, reopening the camera")
        cam.failed = True
      if cam.failed:
        # a session that died within seconds counts toward the back-off; one that streamed a while resets it
        fail_streak = fail_streak + 1 if now - cam_opened_t < 10.0 else 1
        next_open = now + reopen_delay(fail_streak)
        if fail_streak <= 3 or fail_streak % 10 == 0:
          delay = reopen_delay(fail_streak)
          why = getattr(cam, "fail_reason", "") or "no frames"
          cloudlog.warning(f"blindspotd: camera dropped ({why}), reopening in {delay:.1f} s ({fail_streak} in a row)")
        try:
          if fail_streak in (3, 6) and hasattr(cam, "reset"):
            # sessions keep dying right away: reset the camera, which also frees any USB bandwidth left reserved
            cloudlog.warning("blindspotd: resetting the camera")
            cam.reset()
          cam.close()
        except Exception:
          pass
        cam = None
        asm.buf, asm.fid = bytearray(), None
        continue

      if len(asm.frames) > seen:
        total += len(asm.frames) - seen
        last_frame_t = now
        frame = asm.frames[-1]
        video_frame = frame
        if record and not paused and (fmt == VIDEO or now >= next_rec):
          try:
            if rec_dir is None:
              out_dir.mkdir(parents=True, exist_ok=True)
              rec_dir = out_dir / storage.new_recording_name(out_dir, system_time_valid())
              rec_dir.mkdir(exist_ok=True)
              video_seg, next_video, rec_started = 0, now, now
              for old in storage.trim(out_dir, on_card, keep=rec_dir):
                cloudlog.info(f"blindspotd: deleted old recording {old.name} (space)")
            if fmt == VIDEO:
              if video is None or now >= video_end:
                if video is not None:
                  video.close()
                  storage.trim(out_dir, on_card, keep=rec_dir)
                video = MjpegAviWriter(rec_dir / f"{video_seg:04d}_{time.strftime('%H%M%S')}.avi", size[0], size[1], FPS, measure=True)
                video_seg += 1
                video_end = now + VIDEO_SEGMENT
              # constant frame rate, so the video plays at real speed: the camera gives a bit under what's asked, so repeat the
              # latest frame when a tick has no new one. Catch up at most 1 s after a stall.
              next_video = max(next_video, now - 1.0)
              while next_video <= now:
                video.write(ensure_dht(video_frame))
                recorded_s += 1.0 / FPS
                unsaved = True
                next_video += 1.0 / FPS
              if now >= next_sync:
                video.sync()
                next_sync = now + VIDEO_SYNC_EVERY
            else:
              with open(rec_dir / f"{recorded:05d}_{now - t0:08.2f}.jpg", 'wb') as f:
                f.write(ensure_dht(frame))
              recorded += 1
              unsaved = True
              if recorded % 600 == 0:  # every ~5 min
                storage.trim(out_dir, on_card, keep=rec_dir)
          except OSError as e:
            cloudlog.warning(f"blindspotd: writing to {'the card' if on_card else '/data'} failed ({e}), switching to /data")
            if video is not None:
              try:
                video.close()
              except OSError:
                pass
              video = None
            if on_card:
              storage.unmount_card()
            out_dir, on_card, rec_dir = storage.INTERNAL_DIR, False, None
            next_card_check = now + 30.0  # don't retry a failing card right away
          next_rec = now + 1.0 / RECORD_FPS
        if view and now >= next_preview:
          psize = preview_size(size)
          if (rgba := preview_rgba(ensure_dht(frame), psize)) is not None:
            previews += 1
            write_preview(rgba, previews, psize)
          next_preview = now + 1.0 / PREVIEW_FPS
      if len(asm.frames) > 50:
        asm.frames = asm.frames[-1:]
      seen = len(asm.frames)
    outcome = 'done'
  except KeyboardInterrupt:
    outcome = 'done'
  finally:
    if cam is not None:
      try:
        cam.close()
      except Exception:
        pass
    usb_stop.set()
    usb_thread.join(timeout=1.0)
    if video is not None:
      try:
        video.close()  # writes the index, so the last file plays without repair
      except OSError:
        pass
    write_status(outcome, recorded if record else total, None, reconnects, storage='card' if on_card else 'internal',
                 video_s=recorded_s if (record and fmt == VIDEO) else None)
    # join this drive's 1-minute videos into one file, in the background: it can take longer than the manager waits
    # for us. It unmounts the card when done.
    up = on_home_wifi(sm) and upload.enabled() and upload.configured()
    if not (unsaved and fmt == VIDEO and start_stitch(out_dir, on_card, rec_dir, upload=up)) and on_card:
      storage.unmount_card()  # flush and release the card, so it can be pulled once parked
    for p in (PREVIEW_PATH,):
      try:
        os.remove(p)
      except OSError:
        pass
    cloudlog.info(f"blindspotd: stopped, {total} frames, {recorded} jpegs, {recorded_s:.0f} s of video, {reconnects} reconnects")


if __name__ == "__main__":
  main()
