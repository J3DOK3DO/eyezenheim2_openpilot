#!/usr/bin/env python3
"""USB blind-spot camera test, run by the manager while onroad when the BlindspotCam toggle is on.

- streams MJPEG from the USB webcam (UVC over libusb, see tools/blindspot/uvc_grab.py: AGNOS has no uvcvideo)
- with BlindspotCamRecord on, records to rec_<time>/ folders: as video (BlindspotCamFormat 0: 1-minute MJPEG .avi
  files at 10 fps, the camera's JPEGs stored as they are, so almost no CPU), or as 2 JPEG frames a second for offline
  detector tests (BlindspotCamFormat 1). On a USB
  card or flash drive on the hub if there is one (FAT32 or ext4, see storage.py), else /data/media/0/blindspot,
  deleting the oldest recordings to stay under the cap (card: 90% full, internal: 2 GB)
- with BlindspotCamView on, writes a small mirrored preview (160x120 RGBA) to /dev/shm for the driving screen
- publishes its state for the screen's camera icon (/dev/shm/blindspot_status.json)

It only reads from the camera and never feeds anything that drives the car.
"""
import os
import signal
import struct
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import storage
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter
from openpilot.selfdrive.blindspot.stitch import PID_PATH
from openpilot.tools.blindspot.uvc_grab import DEFAULT_VID_PID, Camera, FrameAssembler, ensure_dht, write_status

CARD_CHECK_EVERY = 5.0  # s between looks for a USB card while recording to /data
PREVIEW_PATH = '/dev/shm/blindspot_preview.rgba'
PREVIEW_HEADER = struct.Struct('<HHI')  # width, height, frame counter; then width*height*4 bytes RGBA
PREVIEW_SIZE = (160, 120)
SIZE, FPS = (640, 480), 10
RECORD_FPS = 2.0  # frames mode
VIDEO_SEGMENT = 60.0  # s per .avi file: a power cut loses at most the end of one file's index
VIDEO, FRAMES = 0, 1  # BlindspotCamFormat
PREVIEW_FPS = 8.0
STATUS_EVERY = 0.5
PARAMS_EVERY = 2.0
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


def open_camera_node(vid: int, pid: int) -> bool:
  """Make the camera's usbfs node readable by this (non-root) process. It's a new node after every reconnect."""
  node = find_usb_node(vid, pid)
  if node is None:
    return False
  if not os.access(node, os.R_OK | os.W_OK):
    subprocess.run(['sudo', '-n', 'chmod', '666', node], check=False, timeout=5, capture_output=True)
  return os.access(node, os.R_OK | os.W_OK)


def preview_rgba(jpeg: bytes, size: tuple[int, int] = PREVIEW_SIZE) -> bytes | None:
  """Small mirrored RGBA preview. JPEG draft mode decodes straight at 1/4 scale, so this is a few ms."""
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


def start_stitch(out_dir: Path, unmount: bool) -> bool:
  cmd = [sys.executable, '-m', 'openpilot.selfdrive.blindspot.stitch', str(out_dir),
         '--before', time.strftime('rec_%Y%m%d_%H%M%S')] + (['--unmount'] if unmount else [])
  try:
    subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True
  except OSError as e:
    cloudlog.warning(f"blindspotd: couldn't start joining the videos: {e}")
    return False


def main():
  import usb1

  params = Params()
  vid, pid = DEFAULT_VID_PID
  ctx = usb1.USBContext()
  asm = FrameAssembler()
  cam = None
  record = params.get_bool("BlindspotCamRecord")
  view = int(params.get("BlindspotCamView", return_default=True) or 0)
  fmt = int(params.get("BlindspotCamFormat", return_default=True) or 0)
  rec_dir: Path | None = None
  video: MjpegAviWriter | None = None
  video_seg, next_video, video_frame, video_end = 0, 0.0, b'', 0.0
  recorded_s = 0.0  # seconds of video written
  out_dir, on_card = storage.INTERNAL_DIR, False
  next_card_check = 0.0
  total, last_frame_t, seen, recorded, previews, reconnects = 0, None, 0, 0, 0, 0
  cam_opened_t = 0.0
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
  try:
    Path(PID_PATH).write_text(str(os.getpid()))  # a join still running from the last drive leaves the card mounted
  except OSError:
    pass
  write_status('recording', 0, None, 0)
  try:
    while not stop:
      now = time.monotonic()
      if now >= next_params:
        record = params.get_bool("BlindspotCamRecord")
        view = int(params.get("BlindspotCamView", return_default=True) or 0)
        new_fmt = int(params.get("BlindspotCamFormat", return_default=True) or 0)
        if new_fmt != fmt:
          fmt, rec_dir = new_fmt, None  # a format change starts a new recording
          if video is not None:
            video.close()
            video = None
        next_params = now + PARAMS_EVERY
      if record and not on_card and now >= next_card_check:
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
        write_status('reconnecting' if cam is None else 'recording', total,
                     None if last_frame_t is None else now - last_frame_t, reconnects, storage='card' if on_card else 'internal')
        next_status = now + STATUS_EVERY

      if cam is None:
        try:
          if not open_camera_node(vid, pid):
            raise LookupError("camera not on the bus")
          cam = Camera(usb1, ctx, vid, pid, SIZE, FPS, asm, verbose=False)
          cam.start()
          cam_opened_t = now
          if last_frame_t is not None:
            reconnects += 1
          cloudlog.info(f"blindspotd: camera streaming ({reconnects} reconnects)")
        except Exception as e:  # anything from a camera half on the bus: retry, never crash the recorder
          cam = None
          cloudlog.debug(f"blindspotd: camera not available: {e!r}")
          time.sleep(0.5)
          continue
      try:
        ctx.handleEventsTimeout(tv=0.1)
      except usb1.USBError:
        cam.failed = True
      if not cam.failed and now - max(cam_opened_t, last_frame_t or 0.0) > NO_FRAME_REOPEN:
        # the camera can drop off and come back without libusb telling the open transfers (they just stop):
        # no frames for a few seconds means reopen it
        cloudlog.warning(f"blindspotd: no frames for {NO_FRAME_REOPEN:.0f} s, reopening the camera")
        cam.failed = True
      if cam.failed:
        cloudlog.warning("blindspotd: camera dropped off the bus, reopening")
        try:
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
        if record and (fmt == VIDEO or now >= next_rec):
          try:
            if rec_dir is None:
              out_dir.mkdir(parents=True, exist_ok=True)
              rec_dir = out_dir / time.strftime('rec_%Y%m%d_%H%M%S')
              rec_dir.mkdir(exist_ok=True)
              video_seg, next_video = 0, now
              for old in storage.trim(out_dir, on_card, keep=rec_dir):
                cloudlog.info(f"blindspotd: deleted old recording {old.name} (space)")
            if fmt == VIDEO:
              if video is None or now >= video_end:
                if video is not None:
                  video.close()
                  storage.trim(out_dir, on_card, keep=rec_dir)
                video = MjpegAviWriter(rec_dir / f"{video_seg:04d}_{time.strftime('%H%M%S')}.avi", SIZE[0], SIZE[1], FPS)
                video_seg += 1
                video_end = now + VIDEO_SEGMENT
              # constant frame rate, so the video plays at real speed: the camera gives ~8-10 fps, so repeat the
              # latest frame when a tick has no new one. Catch up at most 1 s after a stall.
              next_video = max(next_video, now - 1.0)
              while next_video <= now:
                video.write(ensure_dht(video_frame))
                recorded_s += 1.0 / FPS
                next_video += 1.0 / FPS
            else:
              with open(rec_dir / f"{recorded:05d}_{now - t0:08.2f}.jpg", 'wb') as f:
                f.write(ensure_dht(frame))
              recorded += 1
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
          if (rgba := preview_rgba(ensure_dht(frame))) is not None:
            previews += 1
            write_preview(rgba, previews)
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
    if video is not None:
      try:
        video.close()  # writes the index, so the last file plays without repair
      except OSError:
        pass
    write_status(outcome, recorded if record else total, None, reconnects, storage='card' if on_card else 'internal',
                 video_s=recorded_s if (record and fmt == VIDEO) else None)
    try:
      os.remove(PID_PATH)
    except OSError:
      pass
    # join this drive's 1-minute videos into one file, in the background: it can take longer than the manager waits
    # for us. It unmounts the card when done.
    if not (recorded_s > 0 and start_stitch(out_dir, on_card)) and on_card:
      storage.unmount_card()  # flush and release the card, so it can be pulled once parked
    for p in (PREVIEW_PATH,):
      try:
        os.remove(p)
      except OSError:
        pass
    cloudlog.info(f"blindspotd: stopped, {total} frames, {recorded} jpegs, {recorded_s:.0f} s of video, {reconnects} reconnects")


if __name__ == "__main__":
  main()
