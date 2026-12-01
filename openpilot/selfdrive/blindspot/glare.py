"""Night fallback for "car beside you": headlight glare in the side camera.

At night the webcam's auto-exposure turns the headlights of a car behind or beside you into a big white blob and the
car itself is invisible, so the car detector (trained on car shapes) misses it. On the first night recording
(rain, 10 min) the detector found a car in 2-4 % of frames; 8 of 8 sampled glare frames were real cars.

This only adds caution (README, "The one rule"): a streetlight counted as a car can only delay a heads-up or hold a
lane change, never start one. It never says a lane is clear: no glare means "no glare seen", not "no car".

Frame: 640x480 side camera looking back along the car, own car's flank on the inner edge (the left edge for the left
camera; `mirror=True` for the right camera). Works on an 80x60 grid (JPEG draft decode at 1/8), a few ms per frame.
Rule (tuned on the night recording, grid units are 8x8 px):
- only at night: >= 20 % of the picture (outside the own-car strip) darker than 40, in some frame of the last 20 s.
  Per frame that fails both ways: a car's glare can wash out a whole night frame, and dark asphalt plus the car's
  own flank pass a brightness test in daylight (14 % of the first day drive). Over 20 s: 99.6 % of night frames,
  0 % of day frames. In daylight use the detector
- saturated cells (V >= 245) outside the own-car strip, in the horizon band y 60-220 px where headlights sit
  (wet-road reflections lie below it, streetlights above)
- near: >= 230 such cells anywhere (a car very close behind/beside you), or
  outer: >= 60 in the outer part x >= 300 px (a car in the next lane)
- on when 3 of the last 5 results say so, held 1 s; results older than STALE_S are unknown (None)
"""
from collections import deque
from io import BytesIO

import numpy as np

GRID = (80, 60)
CELL = 8
BAND = (60 // CELL, 220 // CELL)   # rows
OUTER_X = 300 // CELL               # columns, from the own-car side
NEAR_CELLS = 230
OUTER_CELLS = 60
SAT = 245
DARK_V = 40
NIGHT_DARK_FRACTION = 0.20          # this much of the picture darker than DARK_V: a night frame
NIGHT_HOLD_S = 20.0                 # night until no night frame for this long
HOLD_S = 1.0
STALE_S = 0.5


def own_car_mask(mirror: bool = False) -> np.ndarray:
  """True on the own-car strip: x < 150 at the top widening to x < 240 at the bottom (640x480)."""
  w, h = GRID
  ys = (np.arange(h) + 0.5) * CELL
  xs = (np.arange(w) + 0.5) * CELL
  edge = 150 + (240 - 150) * ys / 480
  m = xs[None, :] < edge[:, None]
  return m[:, ::-1] if mirror else m


def brightness(jpeg: bytes) -> np.ndarray | None:
  """80x60 grid of max(R,G,B) (HSV V) from a camera JPEG, or None if it doesn't decode."""
  from PIL import Image
  try:
    im = Image.open(BytesIO(jpeg))
    im.draft('RGB', (GRID[0], GRID[1]))
    im = im.convert('RGB')
    if im.size != GRID:
      im = im.resize(GRID, Image.BOX)
    return np.asarray(im).max(axis=2)
  except (OSError, ValueError):  # not a JPEG, or cut off
    return None


def dark_frame(v: np.ndarray, mirror: bool = False) -> bool:
  """Enough of the picture is dark for this to be a night frame."""
  return float((v[~own_car_mask(mirror)] < DARK_V).mean()) >= NIGHT_DARK_FRACTION


def glare_says_car(v: np.ndarray, mirror: bool = False, night: bool | None = None) -> bool | None:
  """One frame: True = glare like a car's headlights close by, False = none seen, None = not night (don't know).
  `night`: decided over time by BesideGlare; None = judge from this frame alone."""
  if not (dark_frame(v, mirror) if night is None else night):
    return None
  sat = (v >= SAT) & ~own_car_mask(mirror)
  band = sat[BAND[0]:BAND[1]]
  if mirror:
    band = band[:, ::-1]
  return bool(band.sum() >= NEAR_CELLS or band[:, OUTER_X:].sum() >= OUTER_CELLS)


class BesideGlare:
  """Smooths per-frame results: on when 3 of the last 5 say car, held HOLD_S after."""

  def __init__(self, mirror: bool = False):
    self.mirror = mirror
    self.recent: deque[bool] = deque(maxlen=5)
    self.on_until = -1.0
    self.last_t: float | None = None
    self.last_dark_t: float | None = None  # last night frame

  def update(self, jpeg_or_v, t: float) -> None:
    v = brightness(jpeg_or_v) if isinstance(jpeg_or_v, (bytes, bytearray)) else jpeg_or_v
    if v is not None and dark_frame(v, self.mirror):
      self.last_dark_t = t
    night = self.last_dark_t is not None and t - self.last_dark_t <= NIGHT_HOLD_S
    r = None if v is None else glare_says_car(v, self.mirror, night)
    if r is None:
      self.recent.clear()
      self.last_t = None
      return
    self.recent.append(r)
    self.last_t = t
    if sum(self.recent) >= 3:
      self.on_until = t + HOLD_S

  def beside(self, now: float) -> bool | None:
    """True = car beside you (by glare), None = unknown (no recent night result). Never False-means-clear:
    False only says no glare was seen."""
    if self.last_t is None or now - self.last_t > STALE_S:
      return None
    return now <= self.on_until
