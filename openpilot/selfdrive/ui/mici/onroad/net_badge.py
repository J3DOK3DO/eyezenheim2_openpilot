"""Small icons left of the temperature at the top right of the driving view (temp_badge.py), right to left:

  Wi-Fi    the comma's connection (deviceState): arcs for the signal while on Wi-Fi (a phone hotspot too), the
           cell type ("LTE", "5G") on cellular, a grey crossed-out Wi-Fi with no connection.
  upload   a green arrow going up, pulsing, while a dashcam video goes up to Google Drive (dashcam.py writes
           /dev/shm/dashcam_uploading.json for as long as rclone runs).
  mic      a red mic while the dashcam mic records the cabin's sound (audio.py writes /dev/shm/dashcam_mic.json).

The two files are read at most twice a second, and only count while the process that wrote them is alive (a crash
never leaves an icon up)."""
import json
import math
import os
import time

import raylib_nb as rl

from cereal import log
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget

UPLOADING_PATH = '/dev/shm/dashcam_uploading.json'
MIC_PATH = '/dev/shm/dashcam_mic.json'
CHECK_S = 0.5
MARGIN = 18
GAP = 14
ICON = 26  # the icons' height, like the temperature's text
SHADOW = rl.Color(0, 0, 0, 150)
WHITE, GREY = rl.Color(240, 240, 240, 230), rl.Color(150, 150, 150, 200)
GREEN, RED = rl.Color(60, 220, 110, 255), rl.Color(255, 70, 60, 255)
NT = log.DeviceState.NetworkType
CELL = {NT.cell2G: '2G', NT.cell3G: '3G', NT.cell4G: 'LTE', NT.cell5G: '5G', NT.ethernet: 'ETH'}
STRENGTH_ARCS = {0: 3, 1: 1, 2: 2, 3: 3, 4: 3}  # networkStrength unknown, poor, moderate, good, great


def alive(path: str) -> bool:
  """The status file is there and the process that wrote it still runs."""
  try:
    with open(path) as f:
      pid = int(json.load(f)['pid'])
    os.kill(pid, 0)
    return True
  except PermissionError:
    return True  # someone else's process, but alive
  except (OSError, ValueError, KeyError, TypeError):
    return False


def network(sm) -> tuple[str, int]:
  """('wifi', arcs 1-3) / (the cell label, 0) / ('none', 0)."""
  if not sm.seen['deviceState']:
    return 'none', 0
  ds = sm['deviceState']
  kind = ds.networkType.raw
  if kind == NT.wifi:
    return 'wifi', STRENGTH_ARCS.get(ds.networkStrength.raw, 3)
  if kind in CELL:
    return CELL[kind], 0
  return 'none', 0


class NetBadge(Widget):
  def __init__(self):
    super().__init__()
    self.right: float | None = None  # where the temperature starts (None: the screen's right edge)
    self._next_check = 0.0
    self.uploading = False
    self.mic = False

  def _check(self) -> None:
    now = time.monotonic()
    if now < self._next_check:
      return
    self._next_check = now + CHECK_S
    self.uploading = alive(UPLOADING_PATH)
    self.mic = alive(MIC_PATH)

  def _render(self, content: rl.Rectangle) -> None:
    self._check()
    x = self.right if self.right is not None else content.x + content.width - MARGIN
    y = content.y + MARGIN
    kind, arcs = network(ui_state.sm)
    x = self._draw_network(x - GAP, y, kind, arcs)
    if self.uploading:
      x = self._draw_upload(x - GAP, y)
    if self.mic:
      x = self._draw_mic(x - GAP, y)

  # each draws with its right edge at x and returns its left edge

  @staticmethod
  def _draw_network(x: float, y: float, kind: str, arcs: int) -> float:
    if kind not in ('wifi', 'none'):  # cellular: its type as text
      font = gui_app.font(FontWeight.BOLD)
      size = measure_text_cached(font, kind, ICON - 4, 0)
      rl.draw_text_ex(font, kind, rl.Vector2(x - size.x + 1, y + 3), ICON - 4, 0, SHADOW)
      rl.draw_text_ex(font, kind, rl.Vector2(x - size.x, y + 2), ICON - 4, 0, WHITE)
      return x - size.x
    w = ICON + 6
    cx, cy = x - w / 2, y + ICON - 2  # the arcs' centre: the dot at the bottom
    color = WHITE if kind == 'wifi' else GREY
    shown = arcs if kind == 'wifi' else 3
    for i in range(3):
      r = 7 + i * 7
      c = color if i < shown else rl.Color(color.r, color.g, color.b, 70)
      rl.draw_ring(rl.Vector2(cx, cy), r - 3.5, r, 225, 315, 12, SHADOW)
      rl.draw_ring(rl.Vector2(cx, cy), r - 2.5, r - 0.5, 225, 315, 12, c)
    rl.draw_circle(int(cx), int(cy - 1), 3, color)
    if kind != 'wifi':  # no connection: a slash across it
      rl.draw_line_ex(rl.Vector2(cx - 12, y + 2), rl.Vector2(cx + 12, cy), 4, SHADOW)
      rl.draw_line_ex(rl.Vector2(cx - 12, y + 2), rl.Vector2(cx + 12, cy), 2.5, RED)
    return x - w

  @staticmethod
  def _draw_upload(x: float, y: float) -> float:
    w = ICON - 4
    a = int(150 + 105 * (0.5 + 0.5 * math.sin(time.monotonic() * 5)))  # pulses while it goes up
    color = rl.Color(GREEN.r, GREEN.g, GREEN.b, a)
    cx = x - w / 2
    # an arrow up out of a tray
    rl.draw_triangle(rl.Vector2(cx, y), rl.Vector2(cx - 8, y + 9), rl.Vector2(cx + 8, y + 9), color)
    rl.draw_rectangle_rec(rl.Rectangle(cx - 2.5, y + 8, 5, 10), color)
    rl.draw_rectangle_rec(rl.Rectangle(x - w, y + ICON - 5, w, 3), color)
    rl.draw_rectangle_rec(rl.Rectangle(x - w, y + ICON - 10, 3, 6), color)
    rl.draw_rectangle_rec(rl.Rectangle(x - 3, y + ICON - 10, 3, 6), color)
    return x - w

  @staticmethod
  def _draw_mic(x: float, y: float) -> float:
    w = 18
    cx = x - w / 2
    # the capsule, the holder's curve, the stand
    rl.draw_rectangle_rounded(rl.Rectangle(cx - 5, y, 10, 15), 1.0, 8, SHADOW)
    rl.draw_rectangle_rounded(rl.Rectangle(cx - 4, y + 1, 8, 13), 1.0, 8, RED)
    rl.draw_ring(rl.Vector2(cx, y + 9), 7, 9, 0, 180, 12, RED)
    rl.draw_rectangle_rec(rl.Rectangle(cx - 1, y + 17, 2, 5), RED)
    rl.draw_rectangle_rec(rl.Rectangle(cx - 5, y + 22, 10, 2), RED)
    return x - w
