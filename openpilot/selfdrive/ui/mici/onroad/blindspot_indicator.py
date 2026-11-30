"""Small camera icon by the speedometer while the blind-spot camera test (selfdrive/blindspot/blindspotd.py, or
tools/blindspot/uvc_grab.py run by hand) is recording, and the camera's side view while the left blinker is on.

The grabber writes /dev/shm/blindspot_status.json every half second. The icon blinks red while video is coming in;
if the video stops (camera dropped off the bus, or the grabber died) it turns solid with a "no video" warning, so a
test drive isn't wasted. Nothing shows when no recording has run since boot, and a finished one shows a short
"saved" note.

Side view: blindspotd writes a small mirrored RGBA frame to /dev/shm (decoded there, so the UI only uploads
160x120 pixels a few times a second). BlindspotCamView: 0 off, 1 while the left blinker is on, 2 always.
"""
import struct
import json
import os
import time

import numpy as np
import raylib_nb as rl

from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.polygon import draw_polygon
from openpilot.system.ui.lib.text_measure import measure_text_cached

STATUS_PATH = '/dev/shm/blindspot_status.json'
PREVIEW_PATH = '/dev/shm/blindspot_preview.rgba'
PREVIEW_HEADER = struct.Struct('<HHI')  # width, height, frame counter
PREVIEW_STALE_S = 1.0  # no new preview frame for this long: don't show a frozen picture
PREVIEW_SCALE = 0.75  # 120x90 on screen: clear of the speed above and the PRNDL and gauge row to the right
VIEW_PARAM_EVERY = 2.0
CHECK_EVERY = 0.5  # s between status reads
STALE_S = 3.0  # no status update for this long while recording: the grabber died
NO_VIDEO_S = 3.0  # no frame for this long: the camera stopped
DONE_SHOW_S = 8.0  # how long "saved" stays up after a recording ends
ICON_H = 22

OFF, RECORDING, NO_VIDEO, DONE = 'off', 'recording', 'no_video', 'done'
RED = rl.Color(255, 50, 50, 255)
WARN = rl.Color(255, 176, 0, 255)


def classify(status: dict | None, now: float) -> tuple[str, str]:
  """(state, message) for the icon from the grabber's status (None = no file)."""
  if not status:
    return OFF, ""
  age = now - float(status.get('time', 0))
  state = status.get('state')
  if state == 'done':
    where = " to card" if status.get('storage') == 'card' else ""
    if status.get('video_s') is not None:
      mins = float(status['video_s']) / 60
      what = f"{mins:.0f} min of video" if mins >= 1 else f"{float(status['video_s']):.0f} s of video"
    else:
      what = f"{status.get('frames', 0)} frames"
    return (DONE, f"Blind-spot cam saved {what}{where}") if age < DONE_SHOW_S else (OFF, "")
  if state == 'failed':
    return (NO_VIDEO, "Blind-spot cam: recording stopped") if age < 600 else (OFF, "")
  if age > STALE_S:
    return (NO_VIDEO, "Blind-spot cam: recorder not running") if age < 600 else (OFF, "")
  last = status.get('last_frame_age')
  if state == 'reconnecting' or last is None or last > NO_VIDEO_S:
    return NO_VIDEO, "Blind-spot cam: no video"
  return RECORDING, ""


def camera_polygons(x: float, y: float, h: float) -> list[np.ndarray]:
  """Video camera: body and lens hood (triangle), top-left at (x, y), h tall. Screen coordinates."""
  body = np.array([(x, y + h * 0.15), (x + h * 0.95, y + h * 0.15), (x + h * 0.95, y + h * 0.85), (x, y + h * 0.85)])
  hood = np.array([(x + h * 1.0, y + h * 0.5), (x + h * 1.45, y + h * 0.18), (x + h * 1.45, y + h * 0.82)])
  return [body, hood]


class BlindspotIndicator:
  def __init__(self):
    self._checked = 0.0
    self._status: dict | None = None
    self._mtime = 0.0
    self._view = 0
    self._view_checked = -VIEW_PARAM_EVERY
    self._tex: rl.Texture | None = None
    self._tex_size = (0, 0)
    self._preview_counter = -1
    self._preview_new_at = -1e9
    self._preview_checked = 0.0

  def view_mode(self, params) -> int:
    now = time.monotonic()
    if now - self._view_checked >= VIEW_PARAM_EVERY:
      self._view_checked = now
      try:
        self._view = int(params.get("BlindspotCamView", return_default=True) or 0)
      except Exception:
        self._view = 0
    return self._view

  def _update_preview(self) -> bool:
    """Upload the newest preview frame if there is one. True while the picture is fresh."""
    now = time.monotonic()
    if now - self._preview_checked >= 1 / 15:
      self._preview_checked = now
      try:
        with open(PREVIEW_PATH, 'rb') as f:
          data = f.read()
        w, h, counter = PREVIEW_HEADER.unpack_from(data)
        pixels = data[PREVIEW_HEADER.size:]
        if counter != self._preview_counter and len(pixels) == w * h * 4:
          if self._tex is None or self._tex_size != (w, h):
            if self._tex is not None:
              rl.unload_texture(self._tex)
            img = rl.gen_image_color(w, h, rl.BLACK)
            self._tex = rl.load_texture_from_image(img)
            rl.unload_image(img)
            self._tex_size = (w, h)
          rl.update_texture(self._tex, pixels)
          self._preview_counter = counter
          self._preview_new_at = now
      except (OSError, struct.error, ValueError):
        pass
    return self._tex is not None and now - self._preview_new_at < PREVIEW_STALE_S

  def render_view(self, content: rl.Rectangle, show: bool) -> None:
    """The side camera's (mirrored) picture, in the left of the camera view."""
    if not show or not self._update_preview():
      return
    w, h = self._tex_size[0] * PREVIEW_SCALE, self._tex_size[1] * PREVIEW_SCALE
    x, y = content.x + 8, content.y + content.height - h - 10
    rl.draw_rectangle_rec(rl.Rectangle(x - 3, y - 3, w + 6, h + 6), rl.Color(0, 0, 0, 200))
    rl.draw_texture_ex(self._tex, rl.Vector2(x, y), 0.0, PREVIEW_SCALE, rl.WHITE)
    rl.draw_rectangle_lines_ex(rl.Rectangle(x - 3, y - 3, w + 6, h + 6), 2, rl.Color(255, 176, 0, 230))

  def _read(self) -> None:
    now = time.monotonic()
    if now - self._checked < CHECK_EVERY:
      return
    self._checked = now
    try:
      mtime = os.stat(STATUS_PATH).st_mtime
      if mtime != self._mtime:
        with open(STATUS_PATH) as f:
          self._status = json.load(f)
        self._mtime = mtime
    except (OSError, ValueError):
      self._status = None

  def render(self, icon_pos: rl.Vector2, content: rl.Rectangle) -> None:
    self._read()
    state, message = classify(self._status, time.monotonic())  # CLOCK_MONOTONIC is shared by all processes
    if state == OFF:
      return
    screen = rl.Rectangle(0, 0, gui_app.width, gui_app.height)
    x, y = icon_pos.x, icon_pos.y + 2
    if state == RECORDING:
      on = (rl.get_time() % 1.0) < 0.5  # 1 Hz blink
      color = RED if on else rl.Color(255, 255, 255, 90)
    elif state == DONE:
      color = rl.Color(80, 220, 120, 255)
    else:
      color = WARN
    for poly in camera_polygons(x + 1, y + 1, ICON_H):
      draw_polygon(screen, poly, color=rl.Color(0, 0, 0, 150))
    for poly in camera_polygons(x, y, ICON_H):
      draw_polygon(screen, poly, color=color)
    if state != DONE and self._status and self._status.get('storage') == 'card':
      # "SD" beside the icon: recordings are going to the USB card, not the comma's own storage
      tag_font = gui_app.font(FontWeight.BOLD)
      tx = x + ICON_H * 1.6
      rl.draw_text_ex(tag_font, "SD", rl.Vector2(tx + 1, y + 1), 18, 0, rl.Color(0, 0, 0, 150))
      rl.draw_text_ex(tag_font, "SD", rl.Vector2(tx, y), 18, 0, rl.WHITE)

    if message:
      font = gui_app.font(FontWeight.SEMI_BOLD)
      size = 22
      ext = measure_text_cached(font, message, size, 0)
      w, h = ext.x + 28, ext.y + 10
      box = rl.Rectangle(content.x + (content.width - w) / 2, content.y + 70, w, h)
      fill = rl.Color(0, 90, 30, 215) if state == DONE else rl.Color(150, 20, 20, 225)
      rl.draw_rectangle_rounded(box, 0.5, 8, fill)
      rl.draw_text_ex(font, message, rl.Vector2(box.x + 14, box.y + 5), size, 0, rl.WHITE)
