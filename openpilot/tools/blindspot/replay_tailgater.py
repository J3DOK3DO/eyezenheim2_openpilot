#!/usr/bin/env python3
"""Replay a recorded rear-camera drive through the tailgater logic (selfdrive/blindspot/tailgater.py), on a PC.

  replay_tailgater.py drive_111812.avi --start 2026-12-01T11:18:12 rlog0.zst rlog1.zst ... [--out overlay.mp4]

- the video: blindspotd's drive_<HHMMSS>.avi (10 fps). --start is when it began, local time (the recording folder's
  name, or the file name's HHMMSS with the date).
- the rlogs: the same drive's segments, for our speed (carState.vEgo) and the real time (GPS).
- detection: YOLOv8-nano (pip install ultralytics; downloads yolov8n.pt), cars/trucks/buses/motorcycles, like the
  side-camera tests. On the comma the detector will be the same model run with tinygrad.
Prints each tailgater event and a summary; --out writes the video with the followed car and its gap drawn on it.
"""
import argparse
import datetime
import sys

import numpy as np

from openpilot.selfdrive.blindspot.tailgater import TailgaterTracker

VEHICLES = [2, 3, 5, 7]  # COCO: car, motorcycle, bus, truck
FPS = 10.0


def load_speed(rlogs: list[str]) -> np.ndarray:
  """[[unix time, vEgo m/s], ...] from the rlogs, on the GPS clock."""
  from openpilot.tools.lib.logreader import LogReader
  speed, gps = [], []
  for path in rlogs:
    for m in LogReader(path):
      w = m.which()
      if w == 'carState':
        speed.append((m.logMonoTime / 1e9, m.carState.vEgo))
      elif w == 'gpsLocationExternal' and m.gpsLocationExternal.unixTimestampMillis > 0:
        gps.append((m.logMonoTime / 1e9, m.gpsLocationExternal.unixTimestampMillis / 1000))
  if not speed or not gps:
    sys.exit("no carState or GPS time in those rlogs")
  offset = float(np.median([u - t for t, u in gps]))
  a = np.array(sorted(speed))
  a[:, 0] += offset
  return a


def run(video: str, start: float, speed: np.ndarray, out: str | None = None, step: int = 2, model=None):
  """Returns (events, samples): events [(t_on, t_off, min gap)], samples [(t, v, gap, tailgater)]."""
  import cv2
  if model is None:
    from ultralytics import YOLO
    model = YOLO('yolov8n.pt')
  cap = cv2.VideoCapture(video)
  writer = None
  tr = TailgaterTracker()
  events, samples, on_at, min_gap, i = [], [], None, None, 0
  while True:
    ok, im = cap.read()
    if not ok:
      break
    i += 1
    t = start + (i - 1) / FPS
    if (i - 1) % step or t < speed[0, 0] or t > speed[-1, 0]:
      continue
    v = float(np.interp(t, speed[:, 0], speed[:, 1]))
    r = model.predict(im, imgsz=320, conf=0.35, classes=VEHICLES, verbose=False)[0]
    boxes = [tuple(float(x) for x in b.xyxy[0]) for b in r.boxes]
    on = tr.update(boxes, t, v)
    samples.append((t, v, tr.gap, on))
    if on and on_at is None:
      on_at, min_gap = t, tr.gap
    elif on:
      min_gap = min(g for g in (min_gap, tr.gap) if g is not None) if tr.gap is not None else min_gap
    elif on_at is not None:
      events.append((on_at, t, min_gap))
      on_at = None
    if out:
      if writer is None:
        writer = cv2.VideoWriter(out, cv2.VideoWriter_fourcc(*'mp4v'), FPS / step, (im.shape[1], im.shape[0]))
      if tr.track is not None and tr.gap is not None:
        w, cx = tr.track.width, tr.track.cx
        cv2.rectangle(im, (int(cx - w / 2), 200), (int(cx + w / 2), 200 + int(w * 0.8)), (0, 255, 0), 2)
        cv2.putText(im, f"{tr.dist:.0f} m  {tr.gap:.1f} s", (int(cx - w / 2), 190), 0, 0.8, (0, 255, 0), 2)
      cv2.putText(im, f"{v * 2.237:.0f} mph", (10, 30), 0, 0.9, (255, 255, 0), 2)
      if on:
        cv2.rectangle(im, (0, 0), (im.shape[1] - 1, im.shape[0] - 1), (0, 0, 255), 8)
        cv2.putText(im, "TAILGATER", (10, 65), 0, 1.0, (0, 0, 255), 3)
      writer.write(im)
  if on_at is not None:
    events.append((on_at, samples[-1][0], min_gap))
  if writer is not None:
    writer.release()
  return events, samples


def main():
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument('video')
  ap.add_argument('rlogs', nargs='+')
  ap.add_argument('--start', required=True, help="video start, local time: 2026-12-01T11:18:12")
  ap.add_argument('--out', help="write an overlay video here")
  args = ap.parse_args()
  start = datetime.datetime.fromisoformat(args.start).astimezone().timestamp()
  speed = load_speed(args.rlogs)
  events, samples = run(args.video, start, speed, args.out)
  fmt = lambda t: datetime.datetime.fromtimestamp(t).strftime('%H:%M:%S')  # noqa: E731
  for a, b, g in events:
    print(f"tailgater {fmt(a)}-{fmt(b)} ({b - a:.0f} s), closest gap {g:.2f} s")
  fast = [s for s in samples if s[1] >= 12.0]
  print(f"{len(samples)} frames checked with speed ({len(fast)} above 27 mph), {len(events)} tailgater events")


if __name__ == '__main__':
  main()
