#!/usr/bin/env python3
"""Put a drive's camera videos side by side in one MP4, lined up in time. Run on a PC, not on the comma: this
re-encodes every frame, which would take CPU from driving.

  python tools/blindspot/combine.py /path/to/rec_00000031--20261205_152948
    ->  rec_.../drive_152948_combined.mp4      left | rear | right

  --layout grid   2 x 2: left and right on top, rear below (with --road, the comma's road video takes a corner)
  --road FILE     add a video from the comma (e.g. a stitched qcamera.ts); --road-start says when it started
  --mirror-rear   flip the rear view left-right, so it reads like a rear-view mirror
  --height 360    each view's height (width follows 16:9)

Needs ffmpeg. The cameras are lined up by drive_<time>.json, which stitch.py writes: each camera's first frame time
(exact when the recorder saved it, else to the second from the file name). A camera that started later shows black
until it starts; one that's missing is black throughout.
"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CAMERAS = ('left', 'rear', 'right', 'front')
FPS = 30


def _seconds_of_day(hms: str) -> int:
  return int(hms[:2]) * 3600 + int(hms[2:4]) * 60 + int(hms[4:6])


def camera_offsets(meta: dict) -> dict[str, float]:
  """Seconds after the first camera that each camera started. Exact start times are used only when every camera has
  one (mixing exact and to-the-second could be off by up to a second either way)."""
  cams = [c for c in CAMERAS if c in meta]
  if not cams:
    return {}
  if all(meta[c].get('start_wall') for c in cams):
    starts = {c: float(meta[c]['start_wall']) for c in cams}
  else:
    starts = {c: float(_seconds_of_day(meta[c]['start_hms'])) for c in cams}
    first = min(starts.values())
    for c in cams:  # a drive past midnight: 23:59:59 then 00:00:01
      if starts[c] - first > 12 * 3600:
        starts[c] -= 24 * 3600
  t0 = min(starts.values())
  return {c: round(starts[c] - t0, 3) for c in cams}


def find_meta(rec_dir: Path) -> Path:
  metas = sorted(rec_dir.glob('drive_*.json'))
  if not metas:
    raise SystemExit(f"no drive_*.json in {rec_dir}: join the drive first (it's done on the comma after each drive)")
  return metas[0]


def build_command(rec_dir: Path, meta: dict, out: Path, list_dir: Path, layout: str = 'row', height: int = 360,
                  mirror_rear: bool = False, road: Path | None = None, road_offset: float = 0.0,
                  ffmpeg: str = 'ffmpeg') -> list[str]:
  w, h = (height * 16 // 9) // 2 * 2, height // 2 * 2
  offsets = camera_offsets(meta)
  # each view: 30 fps, fitted into w x h with black bars
  fit = (f"setpts=PTS-STARTPTS,fps={FPS},scale={w}:{h}:force_original_aspect_ratio=decrease," +
         f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1")
  cmd = [ffmpeg, '-hide_banner', '-loglevel', 'warning', '-y']
  filters, labels = [], {}
  n = 0
  for cam in CAMERAS:
    if cam not in meta:
      continue
    files = [rec_dir / f for f in meta[cam]['files']]
    lst = list_dir / f'{cam}.txt'
    lst.write_text(''.join(f"file '{str(f.resolve())}'\n" for f in files))
    cmd += ['-f', 'concat', '-safe', '0', '-i', str(lst)]
    flip = ',hflip' if cam == 'rear' and mirror_rear else ''
    pad = f",tpad=start_duration={offsets[cam]}:color=black" if offsets[cam] > 0 else ''
    filters.append(f"[{n}:v]{fit}{flip}{pad}[{cam}]")
    labels[cam] = f'[{cam}]'
    n += 1
  if road is not None:
    cmd += ['-i', str(road)]
    pad = f",tpad=start_duration={road_offset}:color=black" if road_offset > 0 else ''
    filters.append(f"[{n}:v]{fit}{pad}[road]")
    labels['road'] = '[road]'
    n += 1
  if n == 0:
    raise SystemExit("no camera videos listed in the drive's .json")
  # missing views: black, ended with the longest real one (shortest=0 on the stack keeps going until all end)
  black = f"color=black:s={w}x{h}:r={FPS}"
  views = ['left', 'rear', 'right'] if layout == 'row' else ['left', 'right', 'road' if road else 'blank', 'rear']
  inputs = []
  for v in views:
    if v in labels:
      inputs.append(labels[v])
    else:
      filters.append(f"{black},trim=duration=1[{v}_b]")
      inputs.append(f'[{v}_b]')
  if layout == 'row':
    filters.append(f"{''.join(inputs)}hstack=inputs=3:shortest=0[out]")
  else:
    # 2 x 2: left right / road-or-blank rear
    filters.append(f"{''.join(inputs)}xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0:shortest=0:fill=black[out]")
  cmd += ['-filter_complex', ';'.join(filters), '-map', '[out]', '-c:v', 'libx264', '-preset', 'veryfast',
          '-crf', '23', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', str(out)]
  return cmd


def main(argv=None) -> int:
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument('rec_dir', type=Path, help="a recording folder (rec_...), already joined")
  ap.add_argument('--layout', choices=('row', 'grid'), default='row')
  ap.add_argument('--height', type=int, default=360)
  ap.add_argument('--mirror-rear', action='store_true')
  ap.add_argument('--road', type=Path, help="a video from the comma to add (grid layout)")
  ap.add_argument('--road-start', type=float, default=0.0, help="seconds after the first camera that --road starts")
  ap.add_argument('-o', '--out', type=Path)
  args = ap.parse_args(argv)

  ffmpeg = shutil.which('ffmpeg')
  if not ffmpeg:
    print("ffmpeg not found: install it (https://ffmpeg.org, or brew/apt/winget install ffmpeg)", file=sys.stderr)
    return 1
  meta_path = find_meta(args.rec_dir)
  meta = json.loads(meta_path.read_text())
  out = args.out or meta_path.with_name(meta_path.stem + '_combined.mp4')
  layout = 'grid' if args.road else args.layout
  offsets = camera_offsets(meta)
  exact = all(meta[c].get('start_wall') for c in offsets)
  note = '' if exact else '  (lined up to the second only)'
  print(f"cameras: {', '.join(f'{c} +{o:.2f}s' for c, o in offsets.items())}{note}")
  with tempfile.TemporaryDirectory() as tmp:
    cmd = build_command(args.rec_dir, meta, out, Path(tmp), layout, args.height, args.mirror_rear, args.road,
                        args.road_start, ffmpeg)
    r = subprocess.run(cmd)
  if r.returncode == 0:
    print(f"saved {out}")
  return r.returncode


if __name__ == '__main__':
  sys.exit(main())
