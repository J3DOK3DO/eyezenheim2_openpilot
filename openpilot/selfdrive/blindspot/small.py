"""The dashcam's low-res videos, like the comma's own qcamera: each HD minute again at 480x270 (4:3 cameras
360x270), 15 fps, H.264, about 2 MB a minute at most (dashcam.py's LowRes folder; five of them make an Upload video
for Google Drive). Google Drive plays these in the browser (it can't play the HD MJPEG).

- made at low priority, one thread, not while the comma is hot (HOT_C)
- needs PyAV with libx264: openpilot's Python doesn't have it on the comma four, so once:
    python -m pip install --target /data/dashcam/pylib av
"""
import os
import sys
from fractions import Fraction
from io import BytesIO
from pathlib import Path

from openpilot.selfdrive.blindspot import storage, upload
from openpilot.selfdrive.blindspot.avi import read_avi

PARAM = "BlindspotSmall"
HEIGHT = 270
FPS = 15
CODEC_OPTIONS = {'preset': 'superfast', 'crf': '30', 'maxrate': '250k', 'bufsize': '500k'}  # ~1.9 MB/min at most
GOP = 2 * FPS
TIME_BASE = Fraction(1, FPS)
HOT_C = 80.0  # comma above this (deviceState.maxTempC): no new low-res videos until it cools (the drive's end is made anyway)
PYLIB = storage.DATA_DIR / 'pylib'  # PyAV installed here if openpilot's Python doesn't have it


def enabled() -> bool:
  try:
    from openpilot.common.params import Params
    return Params().get_bool(PARAM)
  except Exception:
    return False


def _av():
  """PyAV: openpilot's own if it has it, else the copy installed into PYLIB (`python -m pip install --target
  /data/dashcam/pylib av`: /data survives comma updates, the system's Python folders don't)."""
  try:
    import av
  except ImportError:
    storage.move_old_data()  # an install from before the rename, in /data/blindspot/pylib
    if str(PYLIB) not in sys.path:
      sys.path.append(str(PYLIB))
    import av
  return av


def internet(timeout: float = 3.0) -> bool:
  """Online right now (for dashcam.py's finish at park, which has no deviceState): a web server answers."""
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


def _pts(t0: float, n: int, fps: float) -> int:
  """Frame n of a file starting t0 s into the small video, at its own fps: which FPS tick it falls on."""
  return int((t0 + n / fps) * FPS + 1e-6)


def encode(segs: list[Path], out: Path, sound: bytes | None = None) -> bool:
  """The 1-minute MJPEG files, in order, as one small H.264 mp4. Timed by each file's own frame rate, so it plays at
  real speed. sound: the mic's, from the first file's start (audio.py), as an AAC track. Written as .part and
  renamed when done: a power cut never leaves a half file that looks finished."""
  av = _av()
  from PIL import Image
  from openpilot.selfdrive.blindspot import audio
  tmp = out.with_name(out.name + '.part')
  container = av.open(str(tmp), 'w', format='mp4', options={'movflags': 'frag_keyframe+empty_moov+default_base_moof'})
  stream = None
  size = None
  last_pts = -1
  snd = None
  t0 = 0.0  # this file's start, in seconds of the small video
  try:
    for seg in segs:
      rate = [30.0]
      try:
        # last_pts as it is when each frame comes up (the frames are read one at a time, in this loop)
        (w, h, fps), frames = read_avi(seg, keep=lambda n, t0=t0, rate=rate: _pts(t0, n, rate[0]) > last_pts)  # noqa: B023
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
        snd = audio.Sound(av, container, sound) if sound else None  # added before anything's written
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
        if snd:
          snd.until(float(pts * TIME_BASE))
      t0 += (n + 1) / fps
    if stream is None:
      return False
    container.mux(stream.encode(None))
    if snd:
      snd.close(t0)
  finally:
    container.close()
  if stream is None:
    tmp.unlink(missing_ok=True)
    return False
  os.replace(tmp, out)
  return True


