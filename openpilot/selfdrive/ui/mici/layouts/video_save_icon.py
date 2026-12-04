"""Home screen status-bar icon while the blind-spot camera's video is being saved after a drive.

The same messages show on the driving screen once you're in park (blindspot_indicator.py); this is for commas that
stay powered after the car turns off. After you park, dashcam.py finishes the drive's last minutes (HD, LowRes, Upload) and puts the USB card away. This shows:
- "Saving video": a pulsing white camera, while it works
- "Video saved": a green camera for a few seconds after
- "Card safe to pull": green, for two minutes, when the USB card has been unmounted
- "Video kept in pieces": amber, when finishing failed (the minutes are kept and finished later)
- "Sentry": a slowly blinking red camera while sentry mode records with the car off ("Sentry: no camera" in amber if
  the camera isn't streaming, e.g. the hub's power turns off with the car)
Nothing when there's nothing to save, or if the finishing process died.
"""
import json
import math
import time

import raylib_nb as rl

from openpilot.selfdrive.blindspot.dashcam import STATUS_PATH
from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import SAVE_HIDDEN as HIDDEN, SAVED, SAVING, camera_polygons
from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import STATUS_PATH as CAM_STATUS_PATH
from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import classify_save as classify

SENTRY, SENTRY_NO_CAM = 'sentry', 'sentry_no_cam'
CAM_STALE_S = 3.0
RED = rl.Color(255, 50, 50, 255)


def classify_sentry(status: dict | None, now: float) -> tuple[str, str]:
  """Sentry mode with the car off: recording, or no camera (e.g. the hub's power turns off with the car)."""
  if not status or not status.get('sentry') or now - float(status.get('time', 0)) > CAM_STALE_S:
    return HIDDEN, ""
  last = status.get('last_frame_age')
  if status.get('state') == 'recording' and last is not None and last < CAM_STALE_S:
    return SENTRY, "Sentry"
  return SENTRY_NO_CAM, "Sentry: no camera"
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.polygon import draw_polygon
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget

READ_EVERY = 0.5
ICON_H = 30
FONT_SIZE = 26
GREEN = rl.Color(80, 220, 120, 255)
AMBER = rl.Color(255, 170, 40, 255)


class VideoSaveIcon(Widget):
  def __init__(self, path: str = STATUS_PATH, cam_path: str = CAM_STATUS_PATH):
    super().__init__()
    self._path = path
    self._cam_path = cam_path
    self._status: dict | None = None
    self._cam_status: dict | None = None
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
    try:
      with open(self._cam_path) as f:
        self._cam_status = json.load(f)
    except (OSError, ValueError):
      self._cam_status = None

  def _check(self) -> bool:
    self._read()
    now = time.monotonic()
    state, text = classify(self._status, now)
    if state == HIDDEN:
      state, text = classify_sentry(self._cam_status, now)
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
    elif self._state == SENTRY:
      color = RED if (rl.get_time() % 2.0) < 1.0 else rl.Color(255, 50, 50, 110)  # slow blink
    else:
      color = AMBER
    x, y = self._rect.x, self._rect.y + (self._rect.height - ICON_H) / 2
    screen = rl.Rectangle(0, 0, gui_app.width, gui_app.height)
    for poly in camera_polygons(x, y, ICON_H):
      draw_polygon(screen, poly, color=color)
    font = gui_app.font(FontWeight.SEMI_BOLD)
    ty = self._rect.y + (self._rect.height - FONT_SIZE) / 2
    rl.draw_text_ex(font, self._text, rl.Vector2(x + ICON_H * 1.5 + 10, ty), FONT_SIZE, 0,
                    rl.WHITE if self._state in (SAVING, SENTRY) else color)
