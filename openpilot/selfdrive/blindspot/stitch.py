"""Join a drive's 1-minute video files into one file per drive, on the comma, after the drive.

While driving, blindspotd writes 1-minute .avi files, so a power cut can only cost the last minute. When it stops
(offroad) it starts this as a separate process, since joining an hour of video takes longer than the manager waits for
blindspotd to exit:

  rec_20261130_152948/0000_152948.avi, 0001_153048.avi, ...  ->  rec_20261130_152948/drive_152948.avi

With several cameras each one's files carry its name, and each camera is joined into its own file:

  left_0000_152948.avi, rear_0000_152948.avi, right_0000_152949.avi, ...
    ->  drive_152948_left.avi, drive_152948_rear.avi, drive_152948_right.avi, and drive_152948.json

drive_<time>.json says when each camera's first frame was taken (from <cam>_start.txt, which the recorder writes, else
the time in the first file's name, to the second), its frame rate and frame count, so tools/blindspot/combine.py can
line the cameras up in one video on a PC.

- the frames are copied as they are (no re-encoding): reading and writing ~450 MB per hour of driving
- a file cut off by a power loss (no index) is read up to where it ends
- longer than MAX_FRAMES (1 hour) or MAX_BYTES (~13 min at 1080p 30 fps, ~30 at 720p) continues in drive_<time>_2.avi, ... (AVI files
  are limited to 1-2 GB)
- the 1-minute files are deleted only after the joined file is complete, with every frame in it
- a folder left half-done (the comma lost power mid-join) is joined again next time
- with --unmount, unmounts the USB card at the end. While this runs (RUNNING_PATH), blindspotd leaves the card alone
- STATUS_PATH tells the home screen it's saving, then saved (and whether the card can be pulled)
"""
import argparse
import json
import os
import time
import re
import signal
import struct
from collections.abc import Iterator
from pathlib import Path

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import audio, storage, timestamps
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter

CAMERAS = ('left', 'rear', 'right', 'front')
SEGMENT_RE = re.compile(r'^(?:(left|rear|right|front)_)?(\d{4})_(\d{6})\.avi$')
MAX_FRAMES = 30 * 60 * 60  # 1 hour at 30 fps
MAX_BYTES = 1_900_000_000  # and under 2 GB per file (1080p 30 fps is ~9 GB an hour): past 2 GB many players give up on an AVI
RUNNING_PATH = '/dev/shm/blindspot_stitch.pid'
STATUS_PATH = '/dev/shm/blindspot_stitch.json'


def write_status(state: str, done: int, total: int, card: bool, card_removable: bool = False,
                 path: str = STATUS_PATH) -> None:
  """saving / saved / failed, for the home screen. 'time' is CLOCK_MONOTONIC, shared by all processes."""
  data = {'state': state, 'time': time.monotonic(), 'done': done, 'total': total, 'card': card,
          'card_removable': card_removable}
  tmp = f"{path}.{os.getpid()}.tmp"
  try:
    with open(tmp, 'w') as f:
      json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
  except OSError:
    pass


def segments(rec_dir: Path) -> list[Path]:
  """Every camera's 1-minute files."""
  return sorted(p for p in rec_dir.iterdir() if SEGMENT_RE.match(p.name))


def camera_segments(rec_dir: Path) -> dict[str | None, list[Path]]:
  """1-minute files by camera, in order: None for the single-camera names (0000_152948.avi)."""
  out: dict[str | None, list[Path]] = {}
  for p in segments(rec_dir):
    m = SEGMENT_RE.match(p.name)
    out.setdefault(m.group(1), []).append(p)
  for segs in out.values():
    segs.sort(key=lambda p: int(SEGMENT_RE.match(p.name).group(2)))
  return out


def _start_wall(rec_dir: Path, cam: str) -> float | None:
  try:
    return float((rec_dir / f'{cam}_start.txt').read_text().strip())
  except (OSError, ValueError):
    return None


def read_avi(path: Path, keep=None) -> tuple[tuple[int, int, float], Iterator[bytes | None]]:
  """((width, height, fps), the JPEG frames) of one of our MJPEG AVIs, read in order from the movi list.
  fps from the stream header's rate/scale (exact, can be 9.3), else the main header's microseconds per frame.
  `keep(n)` False: frame n is skipped over without reading it (None in its place)."""
  f = open(path, 'rb')
  try:
    head = f.read(4096)
    i = head.index(b'avih')
    usec, = struct.unpack_from('<I', head, i + 8)
    width, height = struct.unpack_from('<2I', head, i + 8 + 32)
    fps = 1_000_000 / usec if usec else 10.0
    j = head.find(b'vidsMJPG')
    if j >= 0:
      scale, rate = struct.unpack_from('<2I', head, j + 8 + 12)
      if scale and rate:
        fps = rate / scale
    movi = head.index(b'movi')
  except BaseException:
    f.close()
    raise

  def frames() -> Iterator[bytes]:
    n = -1
    with f:
      f.seek(movi + 4)
      while True:
        hdr = f.read(8)
        if len(hdr) < 8:
          return
        fourcc, size = hdr[:4], struct.unpack('<I', hdr[4:])[0]
        if fourcc != b'00dc':
          return  # idx1 (the end) or junk after a cut
        n += 1
        if keep is not None and not keep(n):
          f.seek(size + (size & 1), os.SEEK_CUR)
          yield None
          continue
        data = f.read(size)
        if len(data) < size:
          return  # cut off mid-frame
        if size & 1:
          f.read(1)
        yield data
  return (width, height, fps), frames()


def stitch_dir(rec_dir: Path, max_frames: int = MAX_FRAMES, on_segment=None) -> list[Path]:
  """Join rec_dir's 1-minute files into drive_*.avi files, one set per camera; returns them. Nothing to do: [].
  on_segment() is called after each 1-minute file is copied. A camera that fails keeps its 1-minute files (OSError
  after the others are done)."""
  by_cam = camera_segments(rec_dir)
  if not by_cam:
    return []
  for old in rec_dir.glob('*.partial'):
    old.unlink()  # a join cut off by a power loss: the 1-minute files are all still there, redo it
  # one start time names the drive, the earliest camera's, so all its files sort together
  start = min(SEGMENT_RE.match(segs[0].name).group(3) for segs in by_cam.values())
  outputs: list[Path] = []
  info: dict[str, dict] = {}
  failed: list[str] = []
  seconds = 0.0  # the longest camera's video
  for cam in sorted(by_cam, key=lambda c: (c is not None, c or '')):
    segs = by_cam[cam]
    try:
      outs, frames, fps = _stitch_camera(rec_dir, cam, segs, start, max_frames, on_segment)
    except OSError as e:
      failed.append(f"{cam or 'camera'}: {e}")
      continue
    outputs += outs
    if fps:
      seconds = max(seconds, frames / fps)
    if cam is not None and outs:
      info[cam] = {'files': [o.name for o in outs], 'start_wall': _start_wall(rec_dir, cam),
                   'start_hms': SEGMENT_RE.match(segs[0].name).group(3), 'fps': round(fps, 3), 'frames': frames}
      try:
        (rec_dir / f'{cam}_start.txt').unlink()
      except OSError:
        pass
  if info:
    meta = rec_dir / f'drive_{start}.json'
    old = {}
    try:
      old = json.loads(meta.read_text())  # a camera joined on an earlier run
    except (OSError, ValueError):
      pass
    old.update(info)
    meta.write_text(json.dumps(old, indent=1, sort_keys=True))
  if outputs:
    _write_subtitles(rec_dir, start, info, seconds)
    cloudlog.info(f"blindspot stitch: {rec_dir.name}: -> {', '.join(o.name for o in outputs)}")
  if failed:
    raise OSError('; '.join(failed))
  return outputs


def _stitch_camera(rec_dir: Path, cam: str | None, segs: list[Path], start: str, max_frames: int,
                   on_segment, max_bytes: int | None = None) -> tuple[list[Path], int, float]:
  """One camera's files -> drive_<start>[_<cam>][_2].avi. Returns (files, frames, overall fps)."""
  suffix = f'_{cam}' if cam else ''
  outputs: list[Path] = []
  writer: MjpegAviWriter | None = None
  total = 0
  seconds = 0.0  # of video in the current output, from each 1-minute file's own (measured) rate
  all_seconds = 0.0

  def close_writer() -> None:
    if writer.frames and seconds > 0:
      writer.set_fps(writer.frames / seconds)  # the joined file keeps the real rate, not the rate asked for
    writer.close()

  for seg in segs:
    try:
      (w, h, fps), frames = read_avi(seg)
    except (OSError, ValueError, struct.error):
      cloudlog.warning(f"blindspot stitch: skipping unreadable {seg}")
      continue
    for frame in frames:
      if writer is None or writer.frames >= max_frames or writer.f.tell() + len(frame) > (max_bytes or MAX_BYTES):
        if writer is not None:
          close_writer()
          seconds = 0.0
        name = f"drive_{start}{suffix}.avi" if not outputs else f"drive_{start}{suffix}_{len(outputs) + 1}.avi"
        outputs.append(rec_dir / name)
        writer = MjpegAviWriter(rec_dir / (name + '.partial'), w, h, fps)
      writer.write(frame)
      seconds += 1.0 / fps
      all_seconds += 1.0 / fps
      total += 1
    if on_segment is not None:
      on_segment()
  if writer is not None:
    close_writer()
  # check before deleting anything: every frame made it into the joined files
  joined = 0
  for out in outputs:
    _, frames = read_avi(out.with_name(out.name + '.partial'))
    joined += sum(1 for _ in frames)
  if joined != total:
    raise OSError(f"joined {joined} of {total} frames in {rec_dir}")
  for out in outputs:
    os.replace(out.with_name(out.name + '.partial'), out)
  for seg in segs:
    seg.unlink()
  return outputs, total, (total / all_seconds if all_seconds else 0.0)


def _write_subtitles(rec_dir: Path, start: str, info: dict, seconds: float) -> None:
  """drive_<start>.srt, .ass and _overlay.avi: date, time and speed (timestamps.py); drive_<start>.wav: the mic, from the first camera's first frame, else the
  folder's time to the second. Never fails the join."""
  try:
    walls = [v['start_wall'] for v in info.values() if v.get('start_wall')]
    if walls:
      t0 = min(walls)
    else:
      m = re.search(r'(\d{8})_(\d{6})$', rec_dir.name)
      if not m:
        return  # never dated (--unsynced): no clock to show
      t0 = time.mktime(time.strptime(''.join(m.groups()), '%Y%m%d%H%M%S'))
    for old in rec_dir.glob('drive_*.srt'):
      old.unlink()
    for old in rec_dir.glob('drive_*.ass'):
      old.unlink()
    speeds = timestamps.read_speeds(rec_dir)
    timestamps.write_subtitles(rec_dir / f'drive_{start}', t0, seconds, speeds)
    for old in rec_dir.glob('drive_*_overlay.avi*'):
      old.unlink()
    timestamps.write_overlay(rec_dir / f'drive_{start}_overlay.avi', t0, seconds, speeds)
    for old in rec_dir.glob('drive_*.wav'):
      old.unlink()
    audio.join(rec_dir, rec_dir / f'drive_{start}.wav', t0, seconds)
  except (OSError, ValueError) as e:
    cloudlog.warning(f"blindspot stitch: {rec_dir.name}: no subtitles: {e}")


def stitch_running(pid_path: str = RUNNING_PATH) -> bool:
  try:
    pid = int(Path(pid_path).read_text())
    os.kill(pid, 0)
    return True
  except (OSError, ValueError):
    return False


def being_recorded(rec_dir: Path, active_s: float, now: float | None = None) -> bool:
  """A 1-minute file written to in the last `active_s` seconds: blindspotd is still recording into this folder."""
  now = time.time() if now is None else now
  try:
    newest = max(p.stat().st_mtime for p in segments(rec_dir))
  except (OSError, ValueError):
    return False
  return now - newest < active_s


def make_last_small(rec_dir: Path) -> None:
  """The drive's small videos not made yet (its last, shorter piece): joining deletes the 1-minute files (small.py)."""
  try:
    from openpilot.selfdrive.blindspot import small
    if small.enabled() and small.have_encoder() and small.internet():  # only with internet, as in smalld.py
      small.make(rec_dir, final=True)
  except Exception as e:
    cloudlog.warning(f"blindspot stitch: small videos for {rec_dir.name} not made: {e}")


def stitch_all(out_dir: Path, before: str | None = None, card: bool = False, status_path: str = STATUS_PATH,
               finished: list[str] | None = None, active_s: float | None = None) -> bool | None:
  """Every recording folder with 1-minute files, except a drive in progress: one named `before` or later (by hand),
  or, with `active_s`, one still being written to. Folders in `finished` (the recording blindspotd just closed) are
  always joined. Folder names come from the clock, which can be months off right after a reboot (rec_20261012_...
  for a December drive), so blindspotd uses `finished`/`active_s`, never name order.
  Returns True when all joined, False when one failed, None when there was nothing to join."""
  finished = finished or []

  def wanted(d: Path) -> bool:
    if not segments(d):
      return False
    if d.name in finished:
      return True
    if before is not None and d.name >= before:
      return False
    return active_s is None or not being_recorded(d, active_s)

  dirs = [d for d in storage.recording_dirs(out_dir) if wanted(d)]
  if not dirs:
    return None
  total = sum(len(segments(d)) for d in dirs)
  done = 0
  write_status('saving', 0, total, card, path=status_path)

  def progress():
    nonlocal done
    done += 1
    write_status('saving', done, total, card, path=status_path)

  ok = True
  for rec_dir in dirs:
    make_last_small(rec_dir)
    try:
      stitch_dir(rec_dir, on_segment=progress)
    except OSError as e:
      ok = False
      cloudlog.warning(f"blindspot stitch: {rec_dir.name} not joined, the 1-minute files are kept: {e}")
  return ok


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument('out_dir', type=Path)
  ap.add_argument('--before', help="skip recording folders named this or later")
  ap.add_argument('--finished', action='append', default=[], help="a folder to join even if just written (repeatable)")
  ap.add_argument('--skip-active', type=float, metavar='S', help="skip folders with a file written in the last S seconds")
  ap.add_argument('--unmount', action='store_true', help="unmount the USB card when done")
  ap.add_argument('--upload', action='store_true', help="then upload finished drives (upload.py), if it's set up")
  args = ap.parse_args()
  drove_off = []
  if args.upload:
    # blindspotd sends SIGTERM when the car drives off: finish joining (it's quick and the files need it), skip the
    # upload. During the upload, upload.py takes SIGTERM itself and stops rclone.
    signal.signal(signal.SIGTERM, lambda signum, frame: drove_off.append(signum))
  try:
    os.nice(10)  # background work: stay out of the way of anything else
  except OSError:
    pass
  try:
    Path(RUNNING_PATH).write_text(str(os.getpid()))
  except OSError:
    pass
  try:
    card = args.unmount
    result = stitch_all(args.out_dir, args.before, card=card, finished=args.finished, active_s=args.skip_active)
    removable = False
    if args.upload and not drove_off:
      from openpilot.selfdrive.blindspot import upload
      if upload.enabled() and upload.configured():
        if result is not None:
          write_status('failed' if result is False else 'saved', 0, 0, card)  # joined; the card is busy uploading
        # this drive's place first, then the card / the comma's storage: drives recorded without the card go up too
        upload.upload_everywhere(upload.places(args.out_dir), active_s=args.skip_active)
    if args.unmount:
      storage.unmount_card()
      removable = not storage.is_mounted()
  finally:
    try:
      os.remove(RUNNING_PATH)
    except OSError:
      pass
  if result is not None or removable:
    write_status('failed' if result is False else 'saved', 0, 0, card, card_removable=removable)


if __name__ == '__main__':
  main()
