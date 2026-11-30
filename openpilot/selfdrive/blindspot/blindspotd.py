#!/usr/bin/env python3
"""USB blind-spot camera test, run by the manager while onroad when the BlindspotCam toggle is on.

- streams MJPEG from the USB webcam (UVC over libusb, see tools/blindspot/uvc_grab.py: AGNOS has no uvcvideo)
- with BlindspotCamRecord on, saves 2 frames a second to /data/media/0/blindspot/rec_<time>/ for offline
  detector tests, keeping the folder under DISK_CAP_BYTES by deleting the oldest recordings
- with BlindspotCamView on, writes a small mirrored preview (160x120 RGBA) to /dev/shm for the driving screen
- publishes its state for the screen's camera icon (/dev/shm/blindspot_status.json)

It only reads from the camera and never feeds anything that drives the car.
"""
import os
import shutil
import struct
import subprocess
import time
from io import BytesIO
from pathlib import Path

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.tools.blindspot.uvc_grab import DEFAULT_VID_PID, Camera, FrameAssembler, ensure_dht, write_status

OUT_DIR = Path('/data/media/0/blindspot')
PREVIEW_PATH = '/dev/shm/blindspot_preview.rgba'
PREVIEW_HEADER = struct.Struct('<HHI')  # width, height, frame counter; then width*height*4 bytes RGBA
PREVIEW_SIZE = (160, 120)
SIZE, FPS = (640, 480), 10
RECORD_FPS = 2.0
PREVIEW_FPS = 8.0
STATUS_EVERY = 0.5
DISK_CAP_BYTES = 2 * 1024 ** 3
PARAMS_EVERY = 2.0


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


def trim_recordings(out_dir: Path, cap: int = DISK_CAP_BYTES, keep: Path | None = None) -> list[Path]:
  """Delete the oldest rec_* folders until the total is under cap. Never deletes `keep` (the current one)."""
  recs = sorted(p for p in out_dir.glob('rec_*') if p.is_dir())
  sizes = {p: sum(f.stat().st_size for f in p.iterdir() if f.is_file()) for p in recs}
  total, removed = sum(sizes.values()), []
  for p in recs:
    if total <= cap:
      break
    if p == keep:
      continue
    shutil.rmtree(p, ignore_errors=True)
    total -= sizes[p]
    removed.append(p)
  return removed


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


def main():
  import usb1

  params = Params()
  vid, pid = DEFAULT_VID_PID
  ctx = usb1.USBContext()
  asm = FrameAssembler()
  cam = None
  record = params.get_bool("BlindspotCamRecord")
  view = int(params.get("BlindspotCamView", return_default=True) or 0)
  rec_dir: Path | None = None
  total, last_frame_t, seen, recorded, previews, reconnects = 0, None, 0, 0, 0, 0
  next_status = next_rec = next_preview = next_params = 0.0
  t0 = time.monotonic()
  outcome = 'failed'
  cloudlog.info("blindspotd: started")
  write_status('recording', 0, None, 0)
  try:
    while True:
      now = time.monotonic()
      if now >= next_params:
        record = params.get_bool("BlindspotCamRecord")
        view = int(params.get("BlindspotCamView", return_default=True) or 0)
        next_params = now + PARAMS_EVERY
      if now >= next_status:
        write_status('reconnecting' if cam is None else 'recording', total,
                     None if last_frame_t is None else now - last_frame_t, reconnects)
        next_status = now + STATUS_EVERY

      if cam is None:
        try:
          if not open_camera_node(vid, pid):
            raise LookupError("camera not on the bus")
          cam = Camera(usb1, ctx, vid, pid, SIZE, FPS, asm, verbose=False)
          cam.start()
          if last_frame_t is not None:
            reconnects += 1
          cloudlog.info(f"blindspotd: camera streaming ({reconnects} reconnects)")
        except (usb1.USBError, LookupError, OSError, ValueError) as e:
          cam = None
          cloudlog.debug(f"blindspotd: camera not available: {e}")
          time.sleep(0.5)
          continue
      try:
        ctx.handleEventsTimeout(tv=0.1)
      except usb1.USBError:
        cam.failed = True
      if cam.failed:
        cloudlog.warning("blindspotd: camera dropped off the bus, reopening")
        cam.close()
        cam = None
        asm.buf, asm.fid = bytearray(), None
        continue

      if len(asm.frames) > seen:
        total += len(asm.frames) - seen
        last_frame_t = now
        frame = asm.frames[-1]
        if record and now >= next_rec:
          if rec_dir is None:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            rec_dir = OUT_DIR / time.strftime('rec_%Y%m%d_%H%M%S')
            rec_dir.mkdir()
            for old in trim_recordings(OUT_DIR, keep=rec_dir):
              cloudlog.info(f"blindspotd: deleted old recording {old.name} (disk cap)")
          with open(rec_dir / f"{recorded:05d}_{now - t0:08.2f}.jpg", 'wb') as f:
            f.write(ensure_dht(frame))
          recorded += 1
          next_rec = now + 1.0 / RECORD_FPS
          if recorded % 600 == 0:  # every ~5 min
            trim_recordings(OUT_DIR, keep=rec_dir)
        if view and now >= next_preview:
          if (rgba := preview_rgba(ensure_dht(frame))) is not None:
            previews += 1
            write_preview(rgba, previews)
          next_preview = now + 1.0 / PREVIEW_FPS
      if len(asm.frames) > 50:
        asm.frames = asm.frames[-1:]
      seen = len(asm.frames)
  except KeyboardInterrupt:  # the manager stops us with SIGINT when going offroad
    outcome = 'done'
  finally:
    if cam is not None:
      cam.close()
    write_status(outcome, total, None, reconnects)
    for p in (PREVIEW_PATH,):
      try:
        os.remove(p)
      except OSError:
        pass
    cloudlog.info(f"blindspotd: stopped, {total} frames, {recorded} recorded, {reconnects} reconnects")


if __name__ == "__main__":
  main()
