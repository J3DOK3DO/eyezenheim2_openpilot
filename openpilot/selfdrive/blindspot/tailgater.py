"""Tailgater from the rear camera: is a car following us closely, in our lane, for a while?

The rear camera sits inside the rear window looking straight back. Each detection result (car boxes in one frame,
from whichever detector runs) goes into TailgaterTracker.update() with the frame's time and our speed. The answer
goes to /dev/shm/blindspot_rear.json, which controls/lib/tailgate_gap.py reads to open the gap to the car ahead.

How it decides (tuned so far on town driving only; the numbers marked PLACEHOLDER wait for a highway drive and the
calibration clip):
- In our lane: the box's centre is in the middle part of the picture and it isn't one of the boxes the detector
  draws over our own rear shelf (nearly the full width).
- One car at a time: the biggest box in the lane, followed from frame to frame while its size and position change
  little. A different car starts over.
- A follower, not a parked or crossing car: tracked for at least MIN_TRACK_S, and its size steady (a parked car
  shrinks fast as we drive away from it; a crossing car moves sideways and is lost).
- Distance from its width: a car is about CAR_WIDTH_M wide, distance = focal length (px) x width (m) / width (px).
- Tailgater: above MIN_SPEED, time gap (distance / our speed) under ON_GAP_S for ON_S, counted from when the car
  is first tracked (so ~3 s, not tracking time plus ON_S). It ends when the gap opens
  past OFF_GAP_S for OFF_S, the car is lost for LOST_S, or we slow below MIN_SPEED.

Only adds caution, like the rest of the plan: a tailgater makes openpilot leave more room ahead by easing off, never
by braking, and nothing here can shorten a gap or limit braking. No detection, a stale result or night (until the
headlight version exists) means no tailgater, so openpilot behaves as it does without the camera.
"""
import json
import math
import os
import time
from dataclasses import dataclass, field

from openpilot.selfdrive.controls.lib.tailgate_gap import REAR_STATUS_PATH

FRAME_W, FRAME_H = 640, 480
HFOV_DEG = 70.0  # PLACEHOLDER: the webcam's horizontal field of view, until the calibration clip measures it
CAR_WIDTH_M = 1.8
LANE_X = (0.30, 0.70)  # box centre within this part of the width: in line behind us (camera centred in the window)
MAX_BOX_W = 0.80  # wider than this part of the frame: the detector boxing our own rear shelf
MIN_SPEED = 12.0  # m/s (27 mph): below this, close following is normal town driving, and stop-and-go cut-ins
ON_GAP_S = 1.0  # PLACEHOLDER: time gap below this...
ON_S = 3.0  # ...for this long: tailgater
OFF_GAP_S = 1.3  # gap back above this...
OFF_S = 2.0  # ...for this long: no longer
LOST_S = 2.0  # no matching car for this long: track over
MIN_TRACK_S = 3.0  # a car has to stay behind us this long before it counts
MATCH_SIZE = 0.35  # frame to frame, a box this much bigger or smaller is a different car
MATCH_SHIFT = 0.15  # or one this far sideways (part of the frame width)
MAX_SHRINK = 0.25  # per second (log of width): faster than this, we're driving away from it: parked
WIDTH_TAU = 0.5  # s, smoothing of the width


def focal_px(hfov_deg: float = HFOV_DEG, frame_w: int = FRAME_W) -> float:
  return (frame_w / 2) / math.tan(math.radians(hfov_deg) / 2)


def distance_m(width_px: float, f_px: float | None = None) -> float:
  return (focal_px() if f_px is None else f_px) * CAR_WIDTH_M / max(width_px, 1.0)


@dataclass
class Track:
  start: float
  last: float
  width: float  # smoothed, px
  cx: float
  history: list = field(default_factory=list)  # (t, ln width) over the last ~2 s, for the shrink rate

  def shrink_rate(self) -> float:
    """Per second, of ln(width): positive when the car gets smaller (falls back or we pull away)."""
    if len(self.history) < 2 or self.history[-1][0] - self.history[0][0] < 0.5:
      return 0.0
    (t0, w0), (t1, w1) = self.history[0], self.history[-1]
    return (w0 - w1) / (t1 - t0)


def in_lane(box, frame_w: int = FRAME_W) -> bool:
  x1, _, x2, _ = box[:4]
  w, cx = x2 - x1, (x1 + x2) / 2
  return w < MAX_BOX_W * frame_w and LANE_X[0] * frame_w <= cx <= LANE_X[1] * frame_w


class TailgaterTracker:
  def __init__(self, f_px: float | None = None, frame_w: int = FRAME_W):
    self.f_px = focal_px(frame_w=frame_w) if f_px is None else f_px
    self.frame_w = frame_w
    self.track: Track | None = None
    self.tailgater = False
    self._close_since: float | None = None
    self._open_since: float | None = None
    self.gap: float | None = None  # s, the followed car's time gap, when there is one
    self.dist: float | None = None  # m

  def _match(self, boxes, t: float) -> None:
    lane = [b for b in boxes if in_lane(b, self.frame_w)]
    best = max(lane, key=lambda b: b[2] - b[0], default=None)
    tr = self.track
    if tr is not None and t - tr.last > LOST_S:
      tr = self.track = None
    if best is None:
      return
    w, cx = best[2] - best[0], (best[0] + best[2]) / 2
    same = tr is not None and abs(math.log(w / tr.width)) < math.log(1 + MATCH_SIZE) and \
      abs(cx - tr.cx) < MATCH_SHIFT * self.frame_w
    if not same:
      self.track = Track(start=t, last=t, width=w, cx=cx, history=[(t, math.log(w))])
      return
    a = min(1.0, (t - tr.last) / WIDTH_TAU)
    tr.width += a * (w - tr.width)
    tr.cx += a * (cx - tr.cx)
    tr.last = t
    tr.history = [h for h in tr.history if t - h[0] <= 2.0] + [(t, math.log(tr.width))]

  def update(self, boxes, t: float, v_ego: float) -> bool:
    """boxes: [(x1, y1, x2, y2, ...), ...] car/truck boxes in one rear-camera frame. t: seconds (any clock, the same
    every call). v_ego: our speed, m/s. Returns whether a tailgater is on."""
    self._match(boxes, t)
    tr = self.track
    tracked = tr is not None and t - tr.last <= LOST_S and tr.shrink_rate() < MAX_SHRINK
    follower = tracked and t - tr.start >= MIN_TRACK_S  # behind us long enough to count
    if tracked:
      self.dist = distance_m(tr.width, self.f_px)
      self.gap = self.dist / max(v_ego, 0.1)
    else:
      self.dist = self.gap = None
    fast = v_ego >= MIN_SPEED
    close = tracked and fast and self.gap < ON_GAP_S  # counts while the car is still being confirmed
    still_close = tracked and fast and self.gap <= OFF_GAP_S

    if close:
      self._close_since = t if self._close_since is None else self._close_since
    else:
      self._close_since = None
    if self.tailgater and still_close:
      self._open_since = None
    elif self.tailgater:
      self._open_since = t if self._open_since is None else self._open_since
    if not self.tailgater and follower and self._close_since is not None and t - self._close_since >= ON_S:
      self.tailgater, self._open_since = True, None
    elif self.tailgater and (not fast or tr is None or (self._open_since is not None and t - self._open_since >= OFF_S)):
      self.tailgater = False
    return self.tailgater


def write_status(tailgater: bool, gap: float | None, dist: float | None, path: str = REAR_STATUS_PATH) -> None:
  """For tailgate_gap.py: {"time": CLOCK_MONOTONIC s, "tailgater": bool}, plus the gap and distance for logs."""
  data = {'time': time.monotonic(), 'tailgater': bool(tailgater),
          'gap': None if gap is None else round(gap, 2), 'dist': None if dist is None else round(dist, 1)}
  tmp = f"{path}.tmp"
  try:
    with open(tmp, 'w') as f:
      json.dump(data, f)
    os.replace(tmp, path)
  except OSError:
    pass
