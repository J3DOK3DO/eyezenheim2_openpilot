"""Small copies of the dashcam video, like the comma's own qcamera, uploaded while you drive.

The full videos are big (1080p MJPEG, ~16 GB for 30 minutes with three cameras), so they stay on the card and are
never uploaded. These are tiny: every 5 minutes, each camera's last five 1-minute files become
one 480x270 (4:3 cameras: 360x270), 15 fps H.264 .mp4, about 2 MB a minute per camera at most, and go straight up to
Google Drive whenever the comma has internet (a phone hotspot too), into the drive's folder:
comma-dashcam/2026-12-02_09-30-06/small/2026-12-02_09-35-06_front.mp4. Google Drive plays these in the browser (it
can't play the full MJPEG videos).

- smalld.py makes and uploads them, onroad and off (manager: BlindspotCam and BlindspotSmall on), only while online
- stitch.py makes a drive's last pieces before it joins the 1-minute files (they're gone after), if online then
- made at low priority, one thread, and not while the comma is hot (HOT_C)
- needs PyAV with libx264: openpilot's Python doesn't have it on the comma four, so once:
    python -m pip install --target /data/blindspot/pylib av
- stored in each recording folder's small/; each file's upload is marked with <name>.up next to it
"""
import datetime
import fcntl
import os
import re
import subprocess
import sys
from fractions import Fraction
from io import BytesIO
from pathlib import Path

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import stitch, storage, upload

PARAM = "BlindspotSmall"
SUBDIR = 'small'
CHUNK = 5  # 1-minute files per small video
HEIGHT = 270
FPS = 15
CODEC_OPTIONS = {'preset': 'superfast', 'crf': '30', 'maxrate': '250k', 'bufsize': '500k'}  # ~1.9 MB/min at most
GOP = 2 * FPS
TIME_BASE = Fraction(1, FPS)
HOT_C = 80.0  # comma above this (deviceState.maxTempC): no new small videos until it cools (the last one is made anyway)
ACTIVE_S = 120.0  # a folder with a 1-minute file this recent is still being recorded: its last piece waits
LOCK_PATH = '/dev/shm/blindspot_small.lock'
PYLIB = Path('/data/blindspot/pylib')  # PyAV installed here if openpilot's Python doesn't have it
UP = '.up'
_NAME = re.compile(r'^(?:([a-z]+)_)?(\d{3})_(\d{6})\.mp4$')  # small/<camera>_<piece>_<HHMMSS>.mp4
_STARTED = re.compile(r'(\d{8})_(\d{6})$')


def enabled() -> bool:
  try:
    from openpilot.common.params import Params
    return Params().get_bool(PARAM)
  except Exception:
    return False


def _av():
  """PyAV: openpilot's own if it has it, else the copy installed into PYLIB (`python -m pip install --target
  /data/blindspot/pylib av`: /data survives comma updates, the system's Python folders don't)."""
  try:
    import av
  except ImportError:
    if str(PYLIB) not in sys.path:
      sys.path.append(str(PYLIB))
    import av
  return av


def internet(timeout: float = 3.0) -> bool:
  """Online right now (for stitch.py, which has no deviceState): a web server answers."""
  import requests
  for url in ('https://api.open-meteo.com/', 'https://www.google.com/'):
    try:
      requests.head(url, timeout=timeout, allow_redirects=False)
      return True
    except Exception:
      continue
  return False


def setup_needed(camera_on: bool) -> str:
  """What's still missing for the small videos to go up, for the settings toggle ('' when ready). Cheap: no imports
  of PyAV, just whether it's there."""
  import importlib.util
  if not upload.configured():
    return "needs rclone"
  if importlib.util.find_spec('av') is None and not (PYLIB / 'av').is_dir():
    return "needs encoder"
  if not camera_on:
    return "needs camera on"
  return ""


def have_encoder() -> bool:
  try:
    return 'libx264' in _av().codecs_available
  except Exception:
    return False


def out_size(w: int, h: int) -> tuple[int, int]:
  return max(2, round(HEIGHT * w / h / 2) * 2), HEIGHT


def pieces(rec_dir: Path, final: bool) -> list[tuple[str | None, int, list[Path]]]:
  """(camera, piece number, its 1-minute files) for each small video ready to make: all five of its files written
  (the camera has moved on to a later one), or, with `final` (the recording is over), the shorter last one too."""
  out = []
  for cam, segs in stitch.camera_segments(rec_dir).items():
    nums = {int(stitch.SEGMENT_RE.match(p.name).group(2)): p for p in segs}
    top = max(nums)
    for k in sorted({n // CHUNK for n in nums}):
      if final or top >= (k + 1) * CHUNK:
        out.append((cam, k, [nums[n] for n in sorted(nums) if n // CHUNK == k]))
  return out


def small_name(cam: str | None, k: int, first_seg: Path) -> str:
  hms = stitch.SEGMENT_RE.match(first_seg.name).group(3)
  return f"{cam + '_' if cam else ''}{k:03d}_{hms}.mp4"


def _pts(t0: float, n: int, fps: float) -> int:
  """Frame n of a file starting t0 s into the small video, at its own fps: which FPS tick it falls on."""
  return int((t0 + n / fps) * FPS + 1e-6)


def encode(segs: list[Path], out: Path) -> bool:
  """The 1-minute MJPEG files, in order, as one small H.264 mp4. Timed by each file's own frame rate, so it plays at
  real speed. Written as .part and renamed when done: a power cut never leaves a half file that looks finished."""
  av = _av()
  from PIL import Image
  tmp = out.with_name(out.name + '.part')
  container = av.open(str(tmp), 'w', format='mp4', options={'movflags': 'frag_keyframe+empty_moov+default_base_moof'})
  stream = None
  size = None
  last_pts = -1
  t0 = 0.0  # this file's start, in seconds of the small video
  try:
    for seg in segs:
      rate = [30.0]
      try:
        # last_pts as it is when each frame comes up (the frames are read one at a time, in this loop)
        (w, h, fps), frames = stitch.read_avi(seg, keep=lambda n, t0=t0, rate=rate: _pts(t0, n, rate[0]) > last_pts)  # noqa: B023
      except (OSError, ValueError, IndexError):
        continue  # cut off by a power loss before its header: skip it
      rate[0] = fps
      if size is None:
        size = out_size(w, h)
        stream = container.add_stream('libx264', rate=FPS, options=dict(CODEC_OPTIONS))
        stream.width, stream.height = size
        stream.pix_fmt = 'yuv420p'
        stream.codec_context.gop_size = GOP
        stream.codec_context.thread_count = 1
      n = -1
      for n, jpg in enumerate(frames):
        pts = _pts(t0, n, fps)
        if jpg is None or pts <= last_pts:
          continue  # 30 fps in, 15 out: every other frame (the others aren't even read off the card)
        try:
          img = Image.open(BytesIO(jpg))
          img.draft('RGB', size)  # the JPEG decoder scales down as it decodes (1080p: 1/4): cheap
          img = img.convert('RGB')
          if img.size != size:
            img = img.resize(size, Image.BILINEAR)
        except (OSError, ValueError):
          continue
        frame = av.VideoFrame.from_image(img)
        frame.pts = pts
        frame.time_base = TIME_BASE  # not the stream's: the mp4 muxer changes that once it starts
        last_pts = pts
        container.mux(stream.encode(frame))
      t0 += (n + 1) / fps
    if stream is None:
      return False
    container.mux(stream.encode(None))
  finally:
    container.close()
  if stream is None:
    tmp.unlink(missing_ok=True)
    return False
  os.replace(tmp, out)
  return True


def make(rec_dir: Path, final: bool = False, hot: bool = False, encode_fn=None) -> list[Path]:
  """Make the small videos that are ready and not made yet; returns those made. One maker at a time (smalld and
  stitch.py's last piece), so the same piece is never made twice at once."""
  encode_fn = encode_fn or encode
  todo = [(cam, k, segs) for cam, k, segs in pieces(rec_dir, final)
          if not (rec_dir / SUBDIR / small_name(cam, k, segs[0])).exists()]
  if not todo or (hot and not final):
    return []
  made = []
  with open(LOCK_PATH, 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    for cam, k, segs in todo:
      out = rec_dir / SUBDIR / small_name(cam, k, segs[0])
      if out.exists():
        continue  # the other maker did it while we waited
      segs = [s for s in segs if s.exists()]  # joined meanwhile
      if not segs:
        continue
      out.parent.mkdir(exist_ok=True)
      try:
        if encode_fn(segs, out):
          made.append(out)
      except Exception as e:
        cloudlog.warning(f"blindspot small: {rec_dir.name}/{out.name} not made: {e}")
        out.with_name(out.name + '.part').unlink(missing_ok=True)
  return made


def remote_name(rec_name: str, small: str) -> str:
  """2026-12-02_09-35-06_front.mp4: the folder's start plus 5 minutes a piece, and the camera. Not the 1-minute files'
  own times: recorded before the clock was right after a reboot, those can be hours or weeks off (00:36 at 8:44)."""
  m, s = _STARTED.search(rec_name), _NAME.match(small)
  cam, k, hms = s.group(1), int(s.group(2)), s.group(3)
  tail = f"_{cam}" if cam else ''
  if not m:
    return f"{rec_name}_{hms}{tail}.mp4"
  d, start = m.groups()
  t = datetime.datetime(int(d[:4]), int(d[4:6]), int(d[6:]), int(start[:2]), int(start[2:4]), int(start[4:])) + \
      datetime.timedelta(minutes=CHUNK * k)
  return f"{t:%Y-%m-%d_%H-%M-%S}{tail}.mp4"


def remote_folder(rec_name: str) -> str:
  m = _STARTED.search(rec_name)
  return upload.video_name(rec_name, 'drive_000000.avi').removesuffix('.avi') if m else f"undated_{rec_name}"


def _piece(name: str) -> int:
  m = _NAME.match(name)
  return int(m.group(2)) if m else -1


def waiting_uploads(out_dir: Path) -> list[tuple[Path, Path]]:
  """(recording folder, small video) not uploaded yet, oldest drive first. Folders still named 'unsynced' (no clock
  yet) wait until they're dated, so their videos go up under the right date."""
  out = []
  for d in storage.recording_dirs(out_dir):
    if storage.is_unsynced(d):
      continue
    sub = d / SUBDIR
    if sub.is_dir():
      out += [(d, p) for p in sorted(sub.glob('*.mp4'), key=lambda p: (_piece(p.name), p.name))
              if _NAME.match(p.name) and not p.with_name(p.name + UP).exists()]
  return out


def upload_waiting(out_dir: Path, run=None, rclone: Path = upload.RCLONE, config: Path = upload.CONFIG,
                   remote: str = upload.REMOTE, folder: str = upload.FOLDER) -> int | None:
  """Upload every small video not up yet; returns how many went up (None: nothing waiting). Stops at the first
  failure (no internet after all): the rest goes next time."""
  todo = waiting_uploads(out_dir)
  if not todo:
    return None

  def default_run(cmd: list[str]) -> int:
    try:
      p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=600)
    except subprocess.TimeoutExpired:
      return 1
    if p.returncode:
      cloudlog.warning(f"blindspot small: rclone: {p.stderr.decode(errors='replace')[-300:]}")
    return p.returncode
  run = run or default_run
  done = 0
  for d, p in todo:
    dest = f"{remote}:{folder}/{remote_folder(d.name)}/{SUBDIR}/{remote_name(d.name, p.name)}"
    cmd = [str(rclone), 'copyto', str(p), dest, '--contimeout', '15s', '--timeout', '60s'] + upload._rclone_opts(config)
    if run(cmd):
      break
    p.with_name(p.name + UP).touch()
    done += 1
  return done
