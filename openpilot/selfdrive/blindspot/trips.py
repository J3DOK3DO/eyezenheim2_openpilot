"""Join recordings that follow each other closely into one video: one trip, one file.

The recorder starts a new recording every time the car sits in Park for a couple of seconds (and after a reboot), so a
trip with a few stops came out as several short videos. Before uploading, recordings that start within TRIP_GAP_S of
the previous one ending are joined into the first one:

  rec_..05--20261201_084156/drive_084156.avi  (1:10)
  rec_..06--20261201_084316/drive_084316.avi  (3:05)  ->  rec_..05--20261201_084156/drive_084156.avi (4:15 + ...)
  rec_..07--20261201_084637/drive_084637.avi  (0:55)

How: the later recordings' videos are moved into the first folder as numbered 1-minute-style pieces (renames, no
copying), its own video too, and stitch.stitch_dir() joins them like any drive. A power cut midway leaves pieces that
the next join finishes. The time between recordings (parked) isn't in the video: it just carries on.

Only recordings that are fully joined, not uploaded yet (once on Drive they stay as they are), not being recorded, on
the same storage, with a known start time (not --unsynced), and with the same cameras at the same size.
"""
import json
import re
import struct
import time
from pathlib import Path

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import stitch, storage, timestamps

TRIP_GAP_S = 10 * 60  # parked less than this between recordings: the same trip
MARKER = '.uploaded'  # upload.MARKER (upload imports this module)
_VIDEO = re.compile(r'^drive_(\d{6})(?:_(left|rear|right|front))?(?:_(\d+))?\.avi$')
_STARTED = re.compile(r'(\d{8})_(\d{6})$')


def started(rec_dir: Path) -> float | None:
  """When the recording started, from its name (comma's clock), else None (--unsynced)."""
  m = _STARTED.search(rec_dir.name)
  if not m:
    return None
  try:
    return time.mktime(time.strptime(''.join(m.groups()), '%Y%m%d%H%M%S'))
  except ValueError:
    return None


def videos(rec_dir: Path) -> dict[str | None, list[Path]]:
  """The joined videos by camera (None: single camera), parts in order."""
  out: dict[str | None, list[tuple[int, Path]]] = {}
  for p in rec_dir.iterdir():
    m = _VIDEO.match(p.name)
    if m:
      out.setdefault(m.group(2), []).append((int(m.group(3) or 1), p))
  return {cam: [p for _, p in sorted(parts)] for cam, parts in out.items()}


def avi_info(path: Path) -> tuple[int, int, int, float]:
  """(width, height, frames, fps) from an AVI's headers, without reading the frames."""
  with open(path, 'rb') as f:
    head = f.read(4096)
  i = head.index(b'avih') + 8
  usec, = struct.unpack_from('<I', head, i)
  frames, = struct.unpack_from('<I', head, i + 16)
  width, height = struct.unpack_from('<2I', head, i + 32)
  fps = 1_000_000 / usec if usec else 10.0
  j = head.find(b'vidsMJPG')
  if j >= 0:
    scale, rate = struct.unpack_from('<2I', head, j + 8 + 12)
    if scale and rate:
      fps = rate / scale
  return width, height, frames, fps


def _shape(vids: dict[str | None, list[Path]]) -> tuple | None:
  """The cameras and their sizes, and how long the longest one ran (s); None if a header can't be read."""
  try:
    sizes, length = [], 0.0
    for cam in sorted(vids, key=lambda c: c or ''):
      infos = [avi_info(p) for p in vids[cam]]
      sizes.append((cam, infos[0][0], infos[0][1]))
      length = max(length, sum(n / fps for _, _, n, fps in infos if fps > 0))
    return tuple(sizes), length
  except (OSError, ValueError, struct.error):
    return None


def _candidates(out_dir: Path, active_s: float | None) -> list[tuple[Path, float, tuple, float]]:
  out = []
  for d in storage.recording_dirs(out_dir):
    if (d / MARKER).exists() or stitch.segments(d) or any(d.glob('*.partial')):
      continue
    if active_s is not None and stitch.being_recorded(d, active_s):
      continue
    start = started(d)
    vids = videos(d)
    if start is None or not vids:
      continue
    shape = _shape(vids)
    if shape is not None:
      out.append((d, start, shape[0], shape[1]))
  return out


def plan(out_dir: Path, gap_s: float = TRIP_GAP_S, active_s: float | None = None) -> list[list[Path]]:
  """Trips of more than one recording, each oldest first (by the recorder's count, as storage orders them)."""
  trips: list[list[Path]] = []
  prev = None  # (dir, start, cams, end) of the last candidate
  for d, start, cams, length in _candidates(out_dir, active_s):
    if prev is not None and prev[2] == cams and -60 <= start - prev[3] <= gap_s:
      if trips and trips[-1][-1] == prev[0]:
        trips[-1].append(d)
      else:
        trips.append([prev[0], d])
    prev = (d, start, cams, start + length)
  return trips


def join_trip(dirs: list[Path]) -> Path:
  """Join the recordings in `dirs` into the first one; the others' folders are removed. Returns the first folder."""
  first = dirs[0]
  hms = _STARTED.search(first.name).group(2)
  meta: dict = {}
  for d in dirs:
    for j in d.glob('drive_*.json'):
      try:
        info = json.loads(j.read_text())
        for cam, v in info.items():
          meta.setdefault(cam, v)  # each camera's start is the first recording's
      except (OSError, ValueError):
        pass
  for cam, v in meta.items():  # stitch_dir picks the start up from here, as from a recording
    if v.get('start_wall') is not None:
      (first / f'{cam}_start.txt').write_text(str(v['start_wall']))
  # pieces numbered in trip order; the first one's time names the joined video (stitch_dir: the first piece's time)
  index: dict[str | None, int] = {}
  for d in dirs:
    for cam, parts in videos(d).items():
      for p in parts:
        n = index.get(cam, 0)
        index[cam] = n + 1
        p.rename(first / f"{cam + '_' if cam else ''}{n:04d}_{hms}.avi")
  for d in dirs:
    for j in d.glob('drive_*.json'):
      j.unlink()
    for sub in [*d.glob('drive_*.srt'), *d.glob('drive_*.ass'), *d.glob('drive_*_overlay.avi')]:
      sub.unlink()  # stitch_dir writes the trip's own
  for d in dirs[1:]:  # the mic's sound: each file is named by when it started, so they just move
    for raw in d.glob('audio_*.raw'):
      raw.rename(first / raw.name)
  for d in dirs:
    for w in d.glob('drive_*.wav'):
      w.unlink()
  speeds = first / timestamps.SPEED_FILE
  for d in dirs[1:]:  # each recording's speed readings, into the trip's (by clock time, so order doesn't matter)
    other = d / timestamps.SPEED_FILE
    if other.exists():
      with open(speeds, 'a') as f:
        f.write(other.read_text())
      other.unlink()
  for d in dirs[1:]:  # the small videos (small.py): named by camera, piece and time, so they just move
    sub = d / 'small'
    if sub.is_dir():
      (first / 'small').mkdir(exist_ok=True)
      for f in sub.iterdir():
        f.rename(first / 'small' / f.name)
      sub.rmdir()
  for d in dirs[1:]:
    try:
      d.rmdir()
    except OSError:
      cloudlog.warning(f"blindspot trips: {d.name} not empty after joining, left there")
  stitch.stitch_dir(first)
  return first


def join_trips(out_dir: Path, gap_s: float = TRIP_GAP_S, active_s: float | None = None) -> int:
  """Join every trip found; returns how many recordings were folded into an earlier one."""
  folded = 0
  for trip in plan(out_dir, gap_s, active_s):
    names = ', '.join(d.name for d in trip)
    try:
      join_trip(trip)
      folded += len(trip) - 1
      cloudlog.info(f"blindspot trips: joined {names}")
    except OSError as e:
      cloudlog.warning(f"blindspot trips: {names}: {e} (the pieces are kept, joined next time)")
  return folded
