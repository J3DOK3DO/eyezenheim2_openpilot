"""A road-sign-yellow diamond while a known pothole (a hole and a wheel) or speed bump (a hump) is coming up
(selfdrive/potholes).

A rough stretch (several close together) keeps it up until we're past the last one, with the count under it
("x4"). Yellow, not orange or red: openpilot's orange alerts mean "do something now" and red "take over now"; a pothole is a
heads-up, like a yellow BUMP sign. Shown for SHOW_S from potholed's warning, on the left at mid-height (open road view,
clear of the speed, clock, lead car column and gear block), fading in and out. Hidden while openpilot shows an alert.
The narrator says "Pothole ahead." at the same time. Drawn on both onroad views, ours and the stock sunnypilot one
(which has no narrator captions, so there the sign is all you see).
"""
import math
import time

import numpy as np
import raylib_nb as rl

from openpilot.selfdrive.potholes.jolts import read_warning
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.polygon import draw_polygon
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget

SHOW_S = 4.0
CHECK_EVERY = 0.2  # s between looks at the warning note
SIGN_YELLOW = (255, 205, 0)  # warning-sign yellow
SIZE = 46  # px from the center to a corner


def diamond(cx: float, cy: float, r: float) -> list[tuple[float, float]]:
  return [(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)]


ROAD_Y = 0.12  # the road line, as a fraction of SIZE below the center
HOLE_W, HOLE_D = 0.34, 0.26  # the hole's half-width and depth (fractions of SIZE)
WHEEL_R = 0.26  # the wheel coming up to it


def pothole_shape(cx: float, cy: float, r: float) -> list[tuple[float, float]]:
  """The hole: a bowl cut down into the road line, with a rough bottom."""
  y0, out = cy + ROAD_Y * r, []
  for k in range(15):
    a = math.pi * k / 14  # 0..pi: right edge, down through the bottom, to the left edge
    rough = 1.0 + 0.12 * math.sin(5 * a + 0.4)
    out.append((cx + HOLE_W * r * math.cos(a), y0 + HOLE_D * r * math.sin(a) * rough))
  return out


def bump_shape(cx: float, cy: float, r: float) -> list[tuple[float, float]]:
  """A speed bump: a smooth hump on the road line, wider than tall."""
  y0, out = cy + ROAD_Y * r, []
  for k in range(17):
    a = math.pi * k / 16  # 0..pi: right foot, over the top, to the left foot
    out.append((cx + 0.42 * r * math.cos(a), y0 - 0.3 * r * math.sin(a) ** 1.3))
  return out


def road_segments(cx: float, cy: float, r: float) -> list[tuple[tuple[float, float], tuple[float, float]]]:
  """The road surface on either side of the hole."""
  y0 = cy + ROAD_Y * r
  return [((cx - 0.64 * r, y0), (cx - HOLE_W * r, y0)), ((cx + HOLE_W * r, y0), (cx + 0.64 * r, y0))]


def wheel(cx: float, cy: float, r: float) -> tuple[float, float, float]:
  """(x, y, radius) of the wheel coming up to the hole, resting on the road just left of it."""
  rr = WHEEL_R * r
  return cx - HOLE_W * r - 0.02 * r, cy + ROAD_Y * r - rr - 0.03 * r, rr


class PotholeSign(Widget):
  def __init__(self):
    super().__init__()
    self._seen: str | None = None
    self._until = 0.0
    self._next_check = 0.0
    self._alpha = 0.0
    self._count = 1  # potholes in the stretch: "x4" under the sign for 2 or more
    self._kind = 'pothole'  # 'pothole', 'rough' or 'bump' (a hump instead of a hole)
    self.hidden = False  # openpilot is showing an alert

  def _render(self, rect: rl.Rectangle) -> None:
    now = time.monotonic()
    if now >= self._next_check:
      self._next_check = now + CHECK_EVERY
      w = read_warning(now)
      if w is not None and w['id'] != self._seen:
        self._seen, self._until = w['id'], now + max(SHOW_S, w['show'])  # a rough stretch: until we're past it
        self._count = w['count']
        self._kind = w['kind']
    target = 1.0 if now < self._until and not self.hidden else 0.0
    self._alpha += (target - self._alpha) * (0.35 if target else 0.15)
    if self._alpha < 0.02:
      return
    a = lambda k: int(255 * self._alpha * k)  # noqa: E731
    cx, cy, r = rect.x + 20 + SIZE, rect.y + rect.height * 0.5, SIZE
    pts = diamond(cx, cy, r)
    # dark halo so it reads over a bright road, then the yellow sign with its inset black border
    self._fill(diamond(cx, cy, r + 3), rl.Color(0, 0, 0, a(0.55)))
    self._fill(pts, rl.Color(*SIGN_YELLOW, a(1.0)))
    inset = diamond(cx, cy, r - 5)
    for i in range(4):
      p, q = inset[i], inset[(i + 1) % 4]
      rl.draw_line_ex(rl.Vector2(*p), rl.Vector2(*q), 2.5, rl.Color(0, 0, 0, a(1.0)))
    black = rl.Color(0, 0, 0, a(1.0))
    if self._kind == 'bump':  # the road with a hump on it
      y0 = cy + ROAD_Y * r
      rl.draw_line_ex(rl.Vector2(cx - 0.64 * r, y0), rl.Vector2(cx + 0.64 * r, y0), 3.5, black)
      self._fill(bump_shape(cx, cy, r), black)
    else:  # the road with a hole in it, and a wheel coming up to it
      for p, q in road_segments(cx, cy, r):
        rl.draw_line_ex(rl.Vector2(*p), rl.Vector2(*q), 3.5, black)
      self._fill(pothole_shape(cx, cy, r), black)
      wx, wy, wr = wheel(cx, cy, r)
      rl.draw_ring(rl.Vector2(wx, wy), wr - 4.0, wr, 0, 360, 32, black)
      rl.draw_circle_v(rl.Vector2(wx, wy), 2.5, black)
    if self._count >= 2:  # how many in this stretch, under the sign
      font = gui_app.font(FontWeight.BOLD)
      text = f"x{self._count}"
      size = 22
      ext = measure_text_cached(font, text, size, 0)
      box = rl.Rectangle(cx - ext.x / 2 - 7, cy + r + 4, ext.x + 14, ext.y + 2)
      rl.draw_rectangle_rounded(box, 0.5, 8, rl.Color(0, 0, 0, a(0.75)))
      rl.draw_text_ex(font, text, rl.Vector2(box.x + 7, box.y + 1), size, 0, rl.Color(*SIGN_YELLOW, a(1.0)))

  @staticmethod
  def _fill(pts: list[tuple[float, float]], color) -> None:
    draw_polygon(rl.Rectangle(0, 0, gui_app.width, gui_app.height), np.array(pts, dtype=np.float32), color=color)
