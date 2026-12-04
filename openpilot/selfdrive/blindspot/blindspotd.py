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
import json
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
from openpilot.selfdrive.blindspot import cameras
from openpilot.selfdrive.blindspot import audio, ptz, timestamps
from openpilot.tools.blindspot.uvc_grab import (SAFE_PACKET, Camera, FrameAssembler, ensure_dht, find_uvc_cameras, packet_cap,
                                                write_status)

CARD_CHECK_EVERY = 5.0  # s between looks for a USB card while recording to /data
PREVIEW_PATH = '/dev/shm/blindspot_preview.rgba'  # the left camera (or the only one), mirrored
RIGHT_PREVIEW_PATH = '/dev/shm/blindspot_preview_right.rgba'  # the right camera, while signalling right
# holding 30 fps in the dark (AE priority 0) left these cameras' pictures black, so let the frame rate drop to
# brighten them (set explicitly: cameras on a powered hub keep the old setting across a reboot)
STEADY_FPS = False
REAR_PREVIEW_PATH = '/dev/shm/blindspot_preview_rear.rgba'  # the rear camera, after flashing the high beams
# Honda STALK_STATUS (0x374, opendbc _honda_common.dbc): byte 5 bit 5 HIGH_BEAM_FLASH (stalk pulled)
STALK_STATUS = 884
FLASH_BYTE, FLASH_MASK = 5, 0x20
REAR_VIEW_S = 10.0  # the rear camera's full-screen view after a flash; flash again to close it early
CAMS_CHECK_EVERY = 5.0  # s between looks at which cameras are plugged in
ACTIVE_S = 10.0  # joining skips a folder with a file written this recently: a recording still going (30 fps = 0.03 s)
PREVIEW_HEADER = struct.Struct('<HHI')  # width, height, frame counter; then width*height*4 bytes RGBA
PREVIEW_SIZE = (320, 240)  # big enough to fill the driving screen on the blinker (at 16:9: 320x180)
# the biggest the camera offers of these: 1080p for the dashcam (plates, signs), else 720p, else 480p
SIZES, FPS = ((1920, 1080), (1280, 720), (640, 480)), 30  # 30 fps: smooth like normal video (10 looked choppy)
# every camera at 1080p when it offers it, with two or three on the hub too. At 720p, three cameras' detailed daytime
# frames (~150 KB) came in at ~12 fps; for smoother video with several cameras, (640, 480) sides and rear
SIDE_SIZES = ((1280, 720), (640, 480))  # with several cameras: the sides and the rear at 720p, the front (a gimbal
REAR_SIZES = SIDE_SIZES  # OBSBOT, set with 'cameras set front <port>') and a lone camera at 1080p: SIZES
RECORD_FPS = 2.0  # frames mode
VIDEO_SEGMENT = 60.0  # s per .avi file: a power cut loses at most the end of one file's index
VIDEO, FRAMES = 0, 1  # BlindspotCamFormat
VIDEO_SYNC_EVERY = 2.0  # s: video is forced onto the storage this often, so a power cut loses at most ~2 s
                        # (Linux otherwise holds new data in memory for up to ~30 s). ~260 kB per sync.
PREVIEW_FPS = 8.0  # the small always-on view, and the blinker view's picture kept ready
PREVIEW_FPS_BLINKER = 15.0  # while a blinker is on and the side camera fills the screen (the screen reads at 15)
STATUS_EVERY = 0.5
PARAMS_EVERY = 2.0
PARK_SAVE_AFTER = 2.0  # s in park before the drive's video is saved: many commas lose power when the car turns off,
                       # so saving after offroad would never happen for them
MOVED_SPEED = 2.0  # m/s (~4.5 mph): faster than this once and Park saves the drive. Without it, sitting in Park for
                   # 2 s after starting the car saved a few-second clip and showed "saving" just as the drive began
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
# Every camera failing at once (LIBUSB_ERROR_IO on submit, all together, again on every reopen) is the hub's USB 2 side
# stuck, not the cameras: resetting each camera doesn't help, only a reboot did. Disconnecting and reconnecting the hub
# they share (its USB 2 half only: the card and the chestnut on its USB 3 half stay) does what the reboot did.
HUB_RESET_STREAK = 4  # each camera this many failures in a row (its own reset, at 3, didn't help)
HUB_RESET_EVERY = 60.0  # s: at most this often, so a hub that won't come back isn't hammered
# After the hub reconnect the cameras are back on USB with new device numbers, but this process never sees them
# ("not found or not accessible"), not even through a fresh libusb context. A new process does: turning the camera
# setting off and on, as by hand, has the manager stop this one and start another. A small helper outside this
# process does the off and on. (Starting the process over with exec left it not running at all.)
RESTART_OFF_S = 4.0
# One camera that drops and comes back on USB gets a new device number, which this process can't see either: it stays
# orange until the recorder restarts. So any camera failing this many times in a row (~30 s) restarts it too.
CAM_RESTART_STREAK = 6
DROPS_PATH = '/dev/shm/blindspot_drops.json'  # this drive's camera dropouts, kept across the recorder's own restarts
DROPS_CARRY_S = 60.0  # a recorder starting this soon after one asked for a restart carries its count on
FULL_CHECK_EVERY = 30.0
REPO_DIR = Path(__file__).resolve().parents[3]  # /data/openpilot
# The kernel caps the memory all USB programs together may have queued (usbfs_memory_mb, 16 MB). The cameras ran into
# it: "usb_submit_urb returned -12" (out of memory) in dmesg, then LIBUSB_ERROR_IO on every camera at once.
USBFS_MEMORY_MB = 256
USBFS_MEMORY_PATH = '/sys/module/usbcore/parameters/usbfs_memory_mb'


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


def common_hub(ports: list[str]) -> str | None:
  """The USB hub every one of these cameras hangs off (its sysfs name), the nearest one: '3-1' for 3-1.3, 3-1.4.2 and
  3-1.4.3. None if they're on different buses or one is plugged straight into the comma (no hub to reset)."""
  paths = []
  for port in ports:
    bus, _, chain = port.partition('-')
    if not bus.isdigit() or not chain or not all(p.isdigit() for p in chain.split('.')):
      return None
    paths.append((bus, chain.split('.')))
  if not paths or len({bus for bus, _ in paths}) != 1:
    return None
  common = []
  for parts in zip(*(chain for _, chain in paths), strict=False):  # stops at the shortest
    if len(set(parts)) != 1:
      break
    common.append(parts[0])
  common = common[:min(len(chain) for _, chain in paths) - 1]  # a hub above every camera, never a camera itself
  return f"{paths[0][0]}-{'.'.join(common)}" if common else None


def all_cameras_stuck(slots) -> bool:
  """Two or more cameras, every one closed and failing HUB_RESET_STREAK times in a row: the hub, not a camera."""
  return len(slots) > 1 and all(sl.cam is None and sl.fail_streak >= HUB_RESET_STREAK for sl in slots.values())


def camera_stuck(slots) -> bool:
  """Some camera closed and failing CAM_RESTART_STREAK times in a row (its own resets, at 3 and 6, didn't help)."""
  return any(sl.cam is None and sl.fail_streak >= CAM_RESTART_STREAK for sl in slots.values())


def reset_hub(hub: str, sys_usb: Path = Path('/sys/bus/usb/devices')) -> bool:
  """Disconnect the hub and connect it again, like unplugging it: everything on it comes back with new device numbers
  (the camera scan picks them up by port). Needs root for sysfs, as open_node does for the usbfs nodes."""
  auth = sys_usb / hub / 'authorized'
  if not auth.exists():
    return False
  cmd = f"echo 0 > {auth} && sleep 1 && echo 1 > {auth}"
  try:
    return subprocess.run(['sudo', '-n', 'sh', '-c', cmd], check=False, timeout=10, capture_output=True).returncode == 0
  except subprocess.TimeoutExpired:
    return False


def raise_usbfs_memory(path: str = USBFS_MEMORY_PATH, mb: int = USBFS_MEMORY_MB) -> int | None:
  """Raise the kernel's cap on queued USB memory to `mb` if it's lower (0 is no cap). The cap it's at after, or None."""
  try:
    current = int(Path(path).read_text())
  except (OSError, ValueError):
    return None
  if current == 0 or current >= mb:
    return current
  try:
    subprocess.run(['sudo', '-n', 'sh', '-c', f"echo {mb} > {path}"], check=False, timeout=5, capture_output=True)
    return int(Path(path).read_text())
  except (OSError, ValueError, subprocess.TimeoutExpired):
    return current


def load_drops(now: float, path: str = DROPS_PATH) -> int:
  """The dropouts so far this drive: kept if the last recorder restarted itself just now, else a new drive (0)."""
  try:
    with open(path) as f:
      d = json.load(f)
    restart_at = d.get('restart_at')
    if restart_at is not None and 0 <= now - float(restart_at) <= DROPS_CARRY_S:
      return int(d.get('drops', 0))
  except (OSError, ValueError, TypeError, AttributeError):
    pass
  return 0


def save_drops(drops: int, restart_at: float | None = None, path: str = DROPS_PATH) -> None:
  tmp = f"{path}.tmp"
  try:
    with open(tmp, 'w') as f:
      json.dump({'drops': drops, 'restart_at': restart_at}, f)
    os.replace(tmp, path)
  except OSError:
    pass


def restart_via_manager(params) -> bool:
  """Turn BlindspotCam off and, from a helper that outlives this process, on again after RESTART_OFF_S. True once off."""
  code = "; ".join(["import time", "from openpilot.common.params import Params", "p = Params()",
                    "p.put_bool('BlindspotCam', False)", f"time.sleep({RESTART_OFF_S})", "p.put_bool('BlindspotCam', True)"])
  env = dict(os.environ, PYTHONPATH=str(REPO_DIR))
  try:
    subprocess.Popen([sys.executable, '-c', code], cwd=str(REPO_DIR), env=env, start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
  except OSError:
    return False
  deadline = time.monotonic() + 3.0
  while time.monotonic() < deadline:
    if not params.get_bool("BlindspotCam"):
      return True
    time.sleep(0.1)
  return False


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


def stalk_flash(frames) -> bool | None:
  """The high-beam flash bit from the car's stalk message in one `can` packet, or None if it isn't in this one."""
  for f in frames:
    if f.address == STALK_STATUS and f.src < 128 and len(f.dat) > FLASH_BYTE:
      return bool(f.dat[FLASH_BYTE] & FLASH_MASK)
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


class CamSlot:
  """One camera's side of the recording: its session (open, reconnect back-off), its frames, its video file."""
  def __init__(self, role: str | None, port: str):
    self.role, self.port = role, port  # role None: the only camera (unnamed files, as always)
    self.asm = FrameAssembler()
    self.cam = None
    self.size: tuple[int, int] | None = None
    self.seen = self.total = self.reconnects = 0
    self.last_frame_t: float | None = None
    self.cam_opened_t = 0.0
    self.fail_streak, self.next_open = 0, 0.0
    self.video: MjpegAviWriter | None = None
    self.video_seg, self.next_video, self.video_end = 0, 0.0, 0.0
    self.video_frame = b''
    self.frame: bytes | None = None  # the newest one
    self.started_dir: Path | None = None  # the recording its <role>_start.txt was written in
    self.recorded = 0

  @property
  def prefix(self) -> str:
    return f"{self.role}_" if self.role else ""

  @property
  def sizes(self):
    return SIDE_SIZES if self.role in ('left', 'right') else REAR_SIZES if self.role == 'rear' else SIZES

  def close_video(self) -> None:
    if self.video is not None:
      try:
        self.video.close()
      except OSError:
        pass
      self.video = None

  def close_cam(self) -> None:
    if self.cam is not None:
      try:
        self.cam.close()
      except Exception:
        pass
      self.cam = None
    self.asm.buf, self.asm.fid = bytearray(), None


def open_node(bus: int, dev: int) -> bool:
  """Make one camera's usbfs node readable by this (non-root) process. It's a new node after every reconnect."""
  node = f"/dev/bus/usb/{bus:03d}/{dev:03d}"
  if not os.path.exists(node):
    return False
  if not os.access(node, os.R_OK | os.W_OK):
    subprocess.run(['sudo', '-n', 'chmod', '666', node], check=False, timeout=5, capture_output=True)
  return os.access(node, os.R_OK | os.W_OK)


def main():
  import usb1

  params = Params()
  usbfs_mb = raise_usbfs_memory()
  cloudlog.info(f"blindspotd: USB memory cap {usbfs_mb} MB" if usbfs_mb else "blindspotd: USB memory cap unknown")
  ctx = usb1.USBContext()
  # USB events (the cameras' frames) are handled on their own thread, so writing files, saving and the preview never
  # keep a camera waiting: a stall longer than the queued transfers breaks the stream.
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

  slots: dict[str | None, CamSlot] = {}  # role -> slot: one per camera plugged in
  next_cams = 0.0
  record = params.get_bool("BlindspotCamRecord")
  view = int(params.get("BlindspotCamView", return_default=True) or 0)
  fmt = int(params.get("BlindspotCamFormat", return_default=True) or 0)
  rec_dir: Path | None = None
  recorded_s = 0.0  # seconds of video written (the longest camera's)
  next_sync = 0.0
  out_dir, on_card = storage.INTERNAL_DIR, False
  next_card_check = 0.0
  previews = 0
  sm = messaging.SubMaster(['carState', 'deviceState', 'pandaStates', 'can'])
  flashing = False  # the high-beam stalk pulled (last STALK_STATUS seen)
  rear_until = 0.0  # the rear camera fills the screen until then
  sentry = params.get_bool("BlindspotCamSentry")
  mic_on = params.get_bool(audio.PARAM)
  mic = audio.Mic()
  next_mic = next_ptz = 0.0
  follow_mode = int(params.get(ptz.FOLLOW_PARAM, return_default=True) or 0)
  follow = ptz.Follow()
  sweep, distance_tap = ptz.Sweep(), ptz.DistanceTap()
  off_since: float | None = None  # car turned off with sentry mode on
  low_since: float | None = None
  volt_filter = VoltageFilter()
  sentry_rearmed = False  # BlindspotSentryStopped cleared for this drive
  rec_started = 0.0
  park_since: float | None = None
  last_hub_reset = -HUB_RESET_EVERY
  drops_before = load_drops(time.monotonic())  # earlier recorders' dropouts this drive
  full, next_full = False, 0.0
  restart = False  # stopping so the manager starts a new recorder
  moved = False  # the car has driven since the last save: Park right after starting it isn't the end of a drive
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
  next_status = next_rec = next_preview = next_params = next_speed = 0.0
  t0 = time.monotonic()
  outcome = 'failed'
  cloudlog.info("blindspotd: started")

  def end_recording():
    nonlocal rec_dir
    for sl in slots.values():
      sl.close_video()
    rec_dir = None

  def totals():
    frames = sum(sl.total for sl in slots.values())
    ages = [now - sl.last_frame_t for sl in slots.values() if sl.last_frame_t is not None and sl.cam is not None]
    return frames, (min(ages) if ages else None), sum(sl.reconnects for sl in slots.values())

  def cam_ages() -> dict[str, float | None] | None:
    """Each named camera's last-frame age, for the screen's per-camera letters (None with one camera)."""
    if not any(sl.role for sl in slots.values()):
      return None
    return {sl.role: (round(now - sl.last_frame_t, 1) if sl.cam is not None and sl.last_frame_t is not None else None)
            for sl in slots.values() if sl.role}

  write_status('recording', 0, None, 0)
  try:
    while not stop:
      now = time.monotonic()
      if now >= next_params:
        record = params.get_bool("BlindspotCamRecord")
        view = int(params.get("BlindspotCamView", return_default=True) or 0)
        sentry = params.get_bool("BlindspotCamSentry")
        mic_on = params.get_bool(audio.PARAM)
        follow_mode = int(params.get(ptz.FOLLOW_PARAM, return_default=True) or 0)
        new_fmt = int(params.get("BlindspotCamFormat", return_default=True) or 0)
        if new_fmt != fmt:
          fmt = new_fmt
          end_recording()  # a format change starts a new recording
        next_params = now + PARAMS_EVERY
        if rec_dir is not None and storage.is_unsynced(rec_dir) and system_time_valid():
          old_name = rec_dir.name  # the clock is set now: name the recording for when it really started
          rec_dir = storage.dated_recording(rec_dir, time.time() - (now - rec_started))
          for sl in slots.values():
            if sl.started_dir is not None and sl.started_dir.name == old_name:
              sl.started_dir = rec_dir
          cloudlog.info(f"blindspotd: clock set, {old_name} -> {rec_dir.name}")

      if now >= next_cams:  # which cameras are plugged in, and which is which
        next_cams = now + CAMS_CHECK_EVERY
        found = {c['port']: c for c in find_uvc_cameras()}
        roles = cameras.assign(list(found), cameras.saved_roles(params))
        if dict(roles) != {r: sl.port for r, sl in slots.items()}:
          gone = [r for r, sl in slots.items() if roles.get(r) != sl.port]
          if gone or (None in roles) != (None in slots):
            end_recording()  # cameras changed (one <-> several, or swapped): a new recording, so files don't mix
          for r in gone:
            slots.pop(r).close_cam()
          for r, port in roles.items():
            if r not in slots:
              slots[r] = CamSlot(r, port)
          cloudlog.info("blindspotd: cameras " + ", ".join(f"{r or 'only'}: {p}" for r, p in sorted(roles.items(), key=str)))
        cam_info = found

      if all_cameras_stuck(slots) and now - last_hub_reset >= HUB_RESET_EVERY:
        last_hub_reset = now
        hub = common_hub([sl.port for sl in slots.values()])
        if hub is None:
          cloudlog.warning("blindspotd: every camera stuck, but they share no hub to reset")
        else:
          for sl in slots.values():
            sl.close_cam()
          ok = reset_hub(hub)
          cloudlog.warning(f"blindspotd: every camera stuck, reconnected the hub {hub}" if ok else
                           f"blindspotd: every camera stuck, couldn't reconnect the hub {hub}")
          if ok and restart_via_manager(params):
            cloudlog.warning("blindspotd: restarting the recorder after the hub reconnect")
            restart = True
            save_drops(drops_before + totals()[2] + 1, time.monotonic())
            break
      elif camera_stuck(slots) and now - last_hub_reset >= HUB_RESET_EVERY:
        last_hub_reset = now
        stuck = ", ".join(str(sl.role or 'camera') for sl in slots.values() if sl.cam is None and sl.fail_streak >= CAM_RESTART_STREAK)
        if restart_via_manager(params):
          cloudlog.warning(f"blindspotd: restarting the recorder, {stuck} stuck")
          restart = True
          save_drops(drops_before + totals()[2] + 1, time.monotonic())
          break
          next_cams = 0.0
          now = time.monotonic()

      sm.update(0)
      car_on = not sm.seen['deviceState'] or sm['deviceState'].started
      # sentry mode keeps recording in park: nothing to save until it stops
      in_park = sm.seen['carState'] and sm['carState'].gearShifter == car.CarState.GearShifter.park and not sentry
      park_since = (park_since or now) if in_park else None
      if sm.seen['carState'] and sm['carState'].vEgo > MOVED_SPEED:
        moved = True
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
        if rec_dir is not None and any(sl.video is not None for sl in slots.values()) and now - rec_started > SENTRY_FOLDER_S:
          finished = rec_dir  # an hour of sentry video: start a new one, join this one now in case power goes
          end_recording()
          stitch_proc = start_stitch(out_dir, False, finished)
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
      elif not paused and park_since is not None and now - park_since >= PARK_SAVE_AFTER and record and moved:
        paused, moved = True, False
        finished = rec_dir
        end_recording()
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
          out_dir, on_card = card, True
          end_recording()  # the next frame starts a new recording on the card
          cloudlog.info(f"blindspotd: recording to the USB card ({card})")
        elif storage.usb_disks():
          next_card_check = now + 60.0  # a card is there but won't mount (exFAT/NTFS?): don't hammer it
          cloudlog.warning("blindspotd: USB card found but it won't mount, format it FAT32 or ext4")
      # pan, tilt or zoom the gimbal camera on request (ptz.py: the terminal now, the voice assistant later)
      if now >= next_ptz:
        next_ptz = now + 0.1
        cmd = ptz.take()
        if cmd is not None:
          res = ptz.run(cmd, slots)
          cloudlog.info(f"blindspotd: camera move: {res['msg']}")
        if follow_mode and sm.seen['carState']:
          cs = sm['carState']
          took = follow.update(follow_mode, cs.leftBlinker, cs.rightBlinker, cs.steeringAngleDeg, now, ptz.mover(slots))
          if took is not None:
            cloudlog.debug(f"blindspotd: camera follows: pan {took} deg")
      # a tap of the distance button tilts the gimbal camera to its next position (every carState: taps are brief)
      if sm.updated['carState'] and sm['carState'].buttonEvents and distance_tap.update(sm['carState'].buttonEvents, now):
        took = sweep.tap(ptz.mover(slots))
        if took is not None:
          cloudlog.info(f"blindspotd: distance button: camera tilted to {took} deg")
      # the cabin's sound from a camera's mic, while recording (audio.py; BlindspotMic)
      if now >= next_mic:
        next_mic = now + 1.0
        mic.update(rec_dir, mic_on, {r: sl.port for r, sl in slots.items()}, now)
      # the speed, once a second while recording with the car on: the drive's subtitles show it (timestamps.py)
      if now >= next_speed and rec_dir is not None and car_on and sm.seen['carState']:
        next_speed = now + 1.0
        timestamps.log_speed(rec_dir, time.time(), sm['carState'].vEgo)  # noqa: TID251  (wall clock, by design)
      if now >= next_full:
        next_full = now + FULL_CHECK_EVERY
        full = record and storage.is_full(out_dir, on_card)
      if now >= next_status:
        frames, age, reconnects = totals()
        save_drops(drops_before + reconnects)
        streaming = any(sl.cam is not None for sl in slots.values())
        write_status('parked' if paused else 'recording' if streaming else 'reconnecting', frames, age, reconnects,
                     storage='card' if on_card else 'internal', sentry=sentry and not car_on,
                     cams=cam_ages(), drops=drops_before + reconnects, full=full)
        next_status = now + STATUS_EVERY

      if usb_error.is_set():
        usb_error.clear()
        for sl in slots.values():
          if sl.cam is not None:
            sl.cam.failed = True
      time.sleep(0.008)  # frames arrive on the USB thread: every 33 ms at 30 fps, so look often enough not to skip one
      now = time.monotonic()
      wrote_this_loop = False

      for sl in list(slots.values()):
        name = sl.role or 'camera'
        if sl.cam is None:
          if now < sl.next_open:
            continue
          info = cam_info.get(sl.port)
          try:
            if info is None or not open_node(info['bus'], info['dev']):
              raise LookupError("camera not on the bus")
            # With several cameras, each is held to single-transaction USB packets (<= 1024 B) from the start: they ask
            # for far more than their MJPEG needs (720p: ~120 kB frames, 3.6 MB/s; 800 B/packet carries 6.4 MB/s),
            # and the first one to start took a 2400 B slot, squeezing the other onto a tiny one (~10 fps each).
            # One camera: what it asks for, and while sessions die right away, every other try the small packets.
            cap = SAFE_PACKET if len(slots) > 1 else packet_cap(sl.fail_streak)
            # auto-exposure priority set back to 1 (STEADY_FPS): a slower frame rate in the dark, but a picture
            sl.cam = Camera(usb1, ctx, info['vid'], info['pid'], sl.sizes, FPS, sl.asm, verbose=False,
                            max_packet=cap, where=(info['bus'], info['dev']), steady_fps=STEADY_FPS)
            sl.cam.start()
            if sl.cam.size != sl.size:
              if sl.video is not None:  # another size mid-drive (a different camera plugged in): a new recording
                end_recording()
              cloudlog.info(f"blindspotd: {name} recording at {sl.cam.size[0]}x{sl.cam.size[1]}, " +
                            f"{getattr(sl.cam, 'packet', None)} B/packet, steady fps {getattr(sl.cam, 'steady', None)}")
              sl.size = sl.cam.size
            sl.cam_opened_t = now
            if sl.last_frame_t is not None:
              sl.reconnects += 1
            if sl.fail_streak <= 3 or sl.fail_streak % 10 == 0:
              cloudlog.info(f"blindspotd: {name} streaming ({sl.reconnects} reconnects)")
          except Exception as e:  # anything from a camera half on the bus: retry, never crash the recorder
            sl.cam = None
            sl.fail_streak += 1
            if sl.fail_streak <= 3 or sl.fail_streak % 10 == 0:
              cloudlog.warning(f"blindspotd: {name} not available ({sl.fail_streak} in a row): {e!r}")
            sl.next_open = now + reopen_delay(sl.fail_streak)
          continue

        cam = sl.cam
        if not cam.failed and now - max(sl.cam_opened_t, sl.last_frame_t or 0.0) > NO_FRAME_REOPEN:
          # the camera can drop off and come back without libusb telling the open transfers (they just stop):
          # no frames for a few seconds means reopen it
          cloudlog.warning(f"blindspotd: {name}: no frames for {NO_FRAME_REOPEN:.0f} s, reopening it")
          cam.failed = True
        if cam.failed:
          # a session that died within seconds counts toward the back-off; one that streamed a while resets it
          sl.fail_streak = sl.fail_streak + 1 if now - sl.cam_opened_t < 10.0 else 1
          sl.next_open = now + reopen_delay(sl.fail_streak)
          if sl.fail_streak <= 3 or sl.fail_streak % 10 == 0:
            why = getattr(cam, "fail_reason", "") or "no frames"
            cloudlog.warning(f"blindspotd: {name} dropped ({why}), reopening in {reopen_delay(sl.fail_streak):.1f} s " +
                             f"({sl.fail_streak} in a row)")
          try:
            if sl.fail_streak in (3, 6) and hasattr(cam, "reset"):
              # sessions keep dying right away: reset the camera, which also frees any USB bandwidth left reserved
              cloudlog.warning(f"blindspotd: resetting the {name}")
              cam.reset()
          except Exception:
            pass
          sl.close_cam()
          continue

        if len(sl.asm.frames) > sl.seen:
          sl.total += len(sl.asm.frames) - sl.seen
          sl.last_frame_t = now
          sl.frame = sl.asm.frames[-1]
          sl.video_frame = sl.frame
          if record and not paused and (fmt == VIDEO or now >= next_rec):
            try:
              if rec_dir is None:
                out_dir.mkdir(parents=True, exist_ok=True)
                rec_dir = out_dir / storage.new_recording_name(out_dir, system_time_valid())
                rec_dir.mkdir(exist_ok=True)
                rec_started = now
                for other in slots.values():
                  other.video_seg, other.next_video, other.started_dir = 0, now, None
                for old in storage.trim(out_dir, on_card, keep=rec_dir):
                  cloudlog.info(f"blindspotd: deleted old recording {old.name} (space)")
              if sl.role and sl.started_dir != rec_dir:  # when this camera's first frame was: lines the views up
                (rec_dir / f"{sl.role}_start.txt").write_text(f"{time.time():.3f}\n")  # noqa: TID251  (wall clock, by design)
                sl.started_dir = rec_dir
              if fmt == VIDEO:
                if sl.video is None or now >= sl.video_end:
                  if sl.video is not None:
                    sl.video.close()
                    storage.trim(out_dir, on_card, keep=rec_dir)
                  sl.video = MjpegAviWriter(rec_dir / f"{sl.prefix}{sl.video_seg:04d}_{time.strftime('%H%M%S')}.avi",
                                            sl.size[0], sl.size[1], FPS, measure=True)
                  sl.video_seg += 1
                  sl.video_end = now + VIDEO_SEGMENT
                # constant frame rate, so the video plays at real speed: the camera gives a bit under what's asked,
                # so repeat the latest frame when a tick has no new one. Catch up at most 1 s after a stall.
                sl.next_video = max(sl.next_video, now - 1.0)
                while sl.next_video <= now:
                  sl.video.write(ensure_dht(sl.video_frame))
                  sl.recorded += 1
                  unsaved = True
                  sl.next_video += 1.0 / FPS
                recorded_s = max(recorded_s, sl.recorded / FPS)
                if now >= next_sync:
                  sl.video.sync()
              else:
                with open(rec_dir / f"{sl.prefix}{sl.recorded:05d}_{now - t0:08.2f}.jpg", 'wb') as f:
                  f.write(ensure_dht(sl.frame))
                sl.recorded += 1
                unsaved = True
                wrote_this_loop = True
                if sl.recorded % 600 == 0:  # every ~5 min
                  storage.trim(out_dir, on_card, keep=rec_dir)
            except OSError as e:
              cloudlog.warning(f"blindspotd: writing to {'the card' if on_card else '/data'} failed ({e}), switching to /data")
              end_recording()
              if on_card:
                storage.unmount_card()
              out_dir, on_card = storage.INTERNAL_DIR, False
              next_card_check = now + 30.0  # don't retry a failing card right away
        if len(sl.asm.frames) > 50:
          sl.asm.frames = sl.asm.frames[-1:]
        sl.seen = len(sl.asm.frames)

      if fmt == VIDEO and now >= next_sync:
        next_sync = now + VIDEO_SYNC_EVERY
      if wrote_this_loop:
        next_rec = now + 1.0 / RECORD_FPS
      # flashing the high beams (pulling the stalk) opens the rear camera full screen, or closes it if it's open
      if sm.updated['can']:
        flash = stalk_flash(sm['can'])
        if flash is not None:
          if flash and not flashing and 'rear' in slots:
            rear_until = 0.0 if now < rear_until else now + REAR_VIEW_S
          flashing = flash
      # the blinker view: the camera on the side being signalled (the only camera, or the left one, otherwise);
      # with no blinker, the rear camera for a while after a flash
      if view and now >= next_preview and slots:
        blinker = sm.seen['carState'] and (sm['carState'].leftBlinker or sm['carState'].rightBlinker)
        right = sm.seen['carState'] and sm['carState'].rightBlinker and 'right' in slots
        rear = not blinker and now < rear_until and 'rear' in slots
        src = slots['right'] if right else slots['rear'] if rear else slots.get('left') or slots.get(None) or slots.get('rear') or slots.get('front')
        if src is not None and src.frame is not None and src.last_frame_t is not None and now - src.last_frame_t < 1.0:
          psize = preview_size(src.size)
          if (rgba := preview_rgba(ensure_dht(src.frame), psize)) is not None:
            previews += 1
            write_preview(rgba, previews, psize, RIGHT_PREVIEW_PATH if right else REAR_PREVIEW_PATH if rear else PREVIEW_PATH)
        next_preview = now + 1.0 / (PREVIEW_FPS_BLINKER if blinker or rear else PREVIEW_FPS)
    outcome = 'reconnecting' if restart else 'done'
  except KeyboardInterrupt:
    outcome = 'done'
  finally:
    mic.close()
    for sl in slots.values():
      sl.close_cam()
    usb_stop.set()
    usb_thread.join(timeout=1.0)
    for sl in slots.values():
      sl.close_video()  # writes the index, so the last file plays without repair
    frames, _, reconnects = totals() if slots else (0, None, 0)
    write_status(outcome, frames, None, reconnects, storage='card' if on_card else 'internal',
                 video_s=recorded_s if (record and fmt == VIDEO) else None)
    # join this drive's 1-minute videos into one file, in the background: it can take longer than the manager waits
    # for us. It unmounts the card when done.
    up = on_home_wifi(sm) and upload.enabled() and upload.configured()
    if restart:
      pass  # back in a few seconds: the video is joined when the drive ends, with the rest
    elif not (unsaved and fmt == VIDEO and start_stitch(out_dir, on_card, rec_dir, upload=up)) and on_card:
      storage.unmount_card()  # flush and release the card, so it can be pulled once parked
    for p in (PREVIEW_PATH, RIGHT_PREVIEW_PATH, REAR_PREVIEW_PATH):
      try:
        os.remove(p)
      except OSError:
        pass
    cloudlog.info(f"blindspotd: stopped, {frames} frames, {recorded_s:.0f} s of video, {reconnects} reconnects, " +
                  f"cameras: {', '.join(str(r or 'only') for r in slots) or 'none'}")


if __name__ == "__main__":
  main()
