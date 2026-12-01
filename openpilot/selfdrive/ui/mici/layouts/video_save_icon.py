"""Home screen status-bar icon while the blind-spot camera's video is being saved after a drive.

After you park, stitch.py joins the drive's 1-minute videos into one file (and unmounts the USB card). This shows:
- "Saving video": a pulsing white camera, while it works
- "Video saved": a green camera for a few seconds after
- "Card safe to pull": green, for two minutes, when the USB card has been unmounted
- "Video kept in pieces": amber, when joining failed (the 1-minute files are kept)
Nothing when there's nothing to save, or if the joining process died (no update for STALE_S).
"""
import json
import math
import time

import raylib_nb as rl

from openpilot.selfdrive.blindspot.stitch import STATUS_PATH
from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import camera_polygons
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.polygon import draw_polygon
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget

HIDDEN, SAVING, SAVED, FAILED = 'hidden', 'saving', 'saved', 'failed'
STALE_S = 20.0  # stitch.py writes after every minute of video joined, well under a second each
SAVED_SHOW_S = 10.0
CARD_SHOW_S = 120.0
FAILED_SHOW_S = 15.0
READ_EVERY = 0.5
ICON_H = 30
FONT_SIZE = 26
GREEN = rl.Color(80, 220, 120, 255)
AMBER = rl.Color(255, 170, 40, 255)


def classify(status: dict | None, now: float) -> tuple[str, str]:
  if not status:
    return HIDDEN, ""
  age = now - float(status.get('time', 0))
  state = status.get('state')
  if state == 'saving':
    return (SAVING, "Saving video") if age < STALE_S else (HIDDEN, "")
  if state == 'saved':
    if status.get('card_removable'):
      return (SAVED, "Card safe to pull") if age < CARD_SHOW_S else (HIDDEN, "")
    return (SAVED, "Video saved") if age < SAVED_SHOW_S else (HIDDEN, "")
  if state == 'failed':
    return (FAILED, "Video kept in pieces") if age < FAILED_SHOW_S else (HIDDEN, "")
  return HIDDEN, ""


class VideoSaveIcon(Widget):
  def __init__(self, path: str = STATUS_PATH):
    super().__init__()
    self._path = path
    self._status: dict | None = None
    self._next_read = 0.0
    self._state, self._text = HIDDEN, ""
    self.set_rect(rl.Rectangle(0, 0, 0, 47))
    # the status bar skips hidden widgets without updating them, so the check runs in the visibility callback
    self.set_visible(self._check)

  def _read(self) -> None:
    now = time.monotonic()
    if now < self._next_read:
      return
    self._next_read = now + READ_EVERY
    try:
      with open(self._path) as f:
        self._status = json.load(f)
    except (OSError, ValueError):
      self._status = None

  def _check(self) -> bool:
    self._read()
    state, text = classify(self._status, time.monotonic())
    if (state, text) != (self._state, self._text) and state != HIDDEN:
      font = gui_app.font(FontWeight.SEMI_BOLD)
      w = ICON_H * 1.5 + 10 + measure_text_cached(font, text, FONT_SIZE, 0).x
      self.set_rect(rl.Rectangle(self._rect.x, self._rect.y, w, 47))
    self._state, self._text = state, text
    return state != HIDDEN

  def _render(self, _):
    if self._state == SAVING:
      a = int(255 * (0.35 + 0.65 * (0.5 - 0.5 * math.cos(rl.get_time() * 5.0))))  # pulse
      color = rl.Color(255, 255, 255, a)
    elif self._state == SAVED:
      color = GREEN
    else:
      color = AMBER
    x, y = self._rect.x, self._rect.y + (self._rect.height - ICON_H) / 2
    screen = rl.Rectangle(0, 0, gui_app.width, gui_app.height)
    for poly in camera_polygons(x, y, ICON_H):
      draw_polygon(screen, poly, color=color)
    font = gui_app.font(FontWeight.SEMI_BOLD)
    ty = self._rect.y + (self._rect.height - FONT_SIZE) / 2
    rl.draw_text_ex(font, self._text, rl.Vector2(x + ICON_H * 1.5 + 10, ty), FONT_SIZE, 0,
                    rl.WHITE if self._state == SAVING else color)
