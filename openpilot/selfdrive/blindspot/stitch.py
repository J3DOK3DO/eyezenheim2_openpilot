"""Join a drive's 1-minute video files into one file per drive, on the comma, after the drive.

While driving, blindspotd writes 1-minute .avi files, so a power cut can only cost the last minute. When it stops
(offroad) it starts this as a separate process, since joining an hour of video takes longer than the manager waits for
blindspotd to exit:

  rec_20261130_152948/0000_152948.avi, 0001_153048.avi, ...  ->  rec_20261130_152948/drive_152948.avi

- the frames are copied as they are (no re-encoding): reading and writing ~450 MB per hour of driving
- a file cut off by a power loss (no index) is read up to where it ends
- longer than MAX_FRAMES (1 hour) continues in drive_<time>_2.avi, ... (AVI files are limited to 1-2 GB)
- the 1-minute files are deleted only after the joined file is complete, with every frame in it
- a folder left half-done (the comma lost power mid-join) is joined again next time
- with --unmount, unmounts the USB card at the end unless a new drive's blindspotd is already using it
"""
import argparse
import os
import re
import struct
from collections.abc import Iterator
from pathlib import Path

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import storage
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter

SEGMENT_RE = re.compile(r'^(\d{4})_(\d{6})\.avi$')
MAX_FRAMES = 10 * 60 * 60  # 1 hour at 10 fps, ~450 MB
PID_PATH = '/dev/shm/blindspotd.pid'


def segments(rec_dir: Path) -> list[Path]:
  return sorted(p for p in rec_dir.iterdir() if SEGMENT_RE.match(p.name))


def read_avi(path: Path) -> tuple[tuple[int, int, int], Iterator[bytes]]:
  """((width, height, fps), the JPEG frames) of one of our MJPEG AVIs, read in order from the movi list."""
  f = open(path, 'rb')
  try:
    head = f.read(4096)
    i = head.index(b'avih')
    usec, = struct.unpack_from('<I', head, i + 8)
    width, height = struct.unpack_from('<2I', head, i + 8 + 32)
    fps = round(1_000_000 / usec) if usec else 10
    movi = head.index(b'movi')
  except BaseException:
    f.close()
    raise

  def frames() -> Iterator[bytes]:
    with f:
      f.seek(movi + 4)
      while True:
        hdr = f.read(8)
        if len(hdr) < 8:
          return
        fourcc, size = hdr[:4], struct.unpack('<I', hdr[4:])[0]
        if fourcc != b'00dc':
          return  # idx1 (the end) or junk after a cut
        data = f.read(size)
        if len(data) < size:
          return  # cut off mid-frame
        if size & 1:
          f.read(1)
        yield data
  return (width, height, fps), frames()


def stitch_dir(rec_dir: Path, max_frames: int = MAX_FRAMES) -> list[Path]:
  """Join rec_dir's 1-minute files into drive_*.avi files; returns them. Nothing to do: []."""
  segs = segments(rec_dir)
  if not segs:
    return []
  for old in rec_dir.glob('*.partial'):
    old.unlink()  # a join cut off by a power loss: the 1-minute files are all still there, redo it
  start = SEGMENT_RE.match(segs[0].name).group(2)
  outputs: list[Path] = []
  writer: MjpegAviWriter | None = None
  total = 0
  for seg in segs:
    try:
      (w, h, fps), frames = read_avi(seg)
    except (OSError, ValueError, struct.error):
      cloudlog.warning(f"blindspot stitch: skipping unreadable {seg}")
      continue
    for frame in frames:
      if writer is None or writer.frames >= max_frames:
        if writer is not None:
          writer.close()
        name = f"drive_{start}.avi" if not outputs else f"drive_{start}_{len(outputs) + 1}.avi"
        outputs.append(rec_dir / name)
        writer = MjpegAviWriter(rec_dir / (name + '.partial'), w, h, fps)
      writer.write(frame)
      total += 1
  if writer is not None:
    writer.close()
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
  cloudlog.info(f"blindspot stitch: {rec_dir.name}: {len(segs)} files -> {', '.join(o.name for o in outputs)}")
  return outputs


def blindspotd_running(pid_path: str = PID_PATH) -> bool:
  try:
    pid = int(Path(pid_path).read_text())
    os.kill(pid, 0)
    return True
  except (OSError, ValueError):
    return False


def stitch_all(out_dir: Path, before: str | None = None) -> None:
  """Every recording folder with 1-minute files, except ones named `before` or later (a drive in progress)."""
  for rec_dir in storage.recording_dirs(out_dir):
    if before is not None and rec_dir.name >= before:
      continue
    try:
      stitch_dir(rec_dir)
    except OSError as e:
      cloudlog.warning(f"blindspot stitch: {rec_dir.name} not joined, the 1-minute files are kept: {e}")


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument('out_dir', type=Path)
  ap.add_argument('--before', help="skip recording folders named this or later")
  ap.add_argument('--unmount', action='store_true', help="unmount the USB card when done")
  args = ap.parse_args()
  try:
    os.nice(10)  # background work: stay out of the way of anything else
  except OSError:
    pass
  stitch_all(args.out_dir, args.before)
  if args.unmount and not blindspotd_running():
    storage.unmount_card()


if __name__ == '__main__':
  main()
